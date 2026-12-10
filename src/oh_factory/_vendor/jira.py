"""Small, transport-neutral extracts from the pinned OpenHands Jira worker."""

import re
from datetime import datetime


def extract_adf_text(adf):
    """Recursively extract plain text from Atlassian Document Format."""
    if not isinstance(adf, dict):
        return adf or ""
    parts = []
    for node in adf.get("content", []):
        if node.get("type") == "text":
            parts.append(node.get("text", ""))
        elif "content" in node:
            parts.append(extract_adf_text(node))
    return " ".join(p for p in parts if p).strip()


def ready_search(label):
    return {
        "jql": f'labels = "{label}" AND statusCategory != Done',
        "fields": ["key", "summary", "description", "status", "updated"],
        "maxResults": 50,
    }


def parse_timestamp(timestamp):
    normalized = re.sub(r"([+-])(\d{2})(\d{2})$", r"\1\2:\3", timestamp)
    return datetime.fromisoformat(normalized)


def comment_payload(text):
    return {
        "body": {
            "type": "doc",
            "version": 1,
            "content": [{
                "type": "paragraph",
                "content": [{"type": "text", "text": text}],
            }],
        }
    }
