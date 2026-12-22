"""
llm.py
Wraps Anthropic API calls for:
  - RAG-grounded Q&A (chat)
  - Structured policy insights (insights feature)
  - CPT code pair analysis (CPT Analyzer feature)

API calls are retried with exponential backoff on transient failures
(rate limits, timeouts, connection errors, 5xx) via _create_with_retry().
"""

import logging
import os
import random
import time

import anthropic
from dotenv import load_dotenv
load_dotenv()

# claude-sonnet-4-20250514 was retired on 2026-06-15.
MODEL = "claude-sonnet-5-6"
# This model always thinks before answering and the thinking counts toward
# max_tokens, so the limit is well above the length of a typical answer (~1,000).
MAX_TOKENS = 8000

MAX_RETRIES = 3     # retry attempts after the initial call
RETRY_BASE_DELAY = 1.0  # seconds; doubles each attempt, plus jitter

# Transient errors worth retrying — auth/bad-request/etc. fail fast instead.
RETRYABLE_ERRORS = (
    anthropic.APIConnectionError,
    anthropic.APITimeoutError,
    anthropic.RateLimitError,
    anthropic.InternalServerError,
)

logger = logging.getLogger(__name__)

_client = None


def _get_client():
    global _client
    if _client is None:
        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            raise ValueError(
                "ANTHROPIC_API_KEY environment variable not set. "
                "Run: export ANTHROPIC_API_KEY=sk-ant-..."
            )
        _client = anthropic.Anthropic(api_key=api_key)
    return _client


def _create_with_retry(client: anthropic.Anthropic, **kwargs):
    """
    Wraps client.messages.create with exponential backoff retry on
    transient errors (rate limits, timeouts, connection issues, 5xx).
    Non-retryable errors (auth, bad request, etc.) propagate immediately.
    """
    for attempt in range(MAX_RETRIES + 1):
        try:
            return client.messages.create(**kwargs)
        except RETRYABLE_ERRORS as e:
            if attempt == MAX_RETRIES:
                raise
            delay = RETRY_BASE_DELAY * (2 ** attempt) + random.uniform(0, 0.5)
            logger.warning(
                "Claude API call failed (%s: %s), retrying in %.1fs (attempt %d/%d)",
                type(e).__name__, e, delay, attempt + 1, MAX_RETRIES,
            )
            time.sleep(delay)


def _answer_text(response) -> str:
    """Return only the text of the answer (a response can start with a thinking block)."""
    text = "".join(block.text for block in response.content if block.type == "text")
    if response.stop_reason == "refusal":
        return "The model declined to answer this question."
    if response.stop_reason == "max_tokens":
        logger.warning("Answer reached max_tokens (%d) and may be cut off", MAX_TOKENS)
        text += "\n\n*(This answer reached the length limit and may be incomplete.)*"
    return text


# ── Chat (RAG Q&A) ───────────────────────────────────────────────────────────

CHAT_SYSTEM = """You are an expert assistant on the 2026 CMS Medicare NCCI (National Correct Coding Initiative) Coding Policy Manual.

Answer the user's question using ONLY the source excerpts provided below. 
- Always cite your sources using the format [SOURCE N] inline.
- If multiple sources support a point, cite all of them.
- If the answer is not found in the sources, say so clearly — do not hallucinate, and do not cite any sources.
- Be concise and precise. Use bullet points for multi-part answers.
- When citing a specific rule or policy, quote the relevant phrase briefly and cite it.
"""

def chat(query: str, context: str, history: list[dict] | None = None) -> str:
    client = _get_client()

    user_message = f"""Here are the relevant excerpts from the 2026 NCCI Medicare Policy Manual:

{context}

---

Question: {query}

Answer based on the sources above. Cite [SOURCE N] inline."""

    messages = []
    if history:
        messages.extend(history)
    messages.append({"role": "user", "content": user_message})

    response = _create_with_retry(
        client,
        model=MODEL,
        max_tokens=MAX_TOKENS,
        system=CHAT_SYSTEM,
        messages=messages,
    )

    return _answer_text(response)


# ── Insights ─────────────────────────────────────────────────────────────────

INSIGHTS_SYSTEM = """You are an expert analyst of the 2026 CMS Medicare NCCI Coding Policy Manual.

Your task is to produce a clear, structured summary of a specific policy topic based on the provided manual excerpts.

Format your response as:
## Overview
2-3 sentence summary of the topic.

## Key Rules
- Bullet list of the most important rules or policies (cite [SOURCE N] for each)

## Important Exceptions or Edge Cases
- Any notable exceptions, special cases, or caveats

## Relevant CPT Code Ranges (if applicable)
- Any specific code ranges or codes mentioned

Keep it practical and precise. A medical coder should be able to act on this summary."""


def get_insights(topic: str, context: str) -> str:
    client = _get_client()

    user_message = f"""Here are excerpts from the 2026 NCCI Medicare Policy Manual relevant to: "{topic}"

{context}

---

Please provide a structured policy summary for: {topic}"""

    response = _create_with_retry(
        client,
        model=MODEL,
        max_tokens=MAX_TOKENS,
        system=INSIGHTS_SYSTEM,
        messages=[{"role": "user", "content": user_message}],
    )

    return _answer_text(response)


# ── CPT Code Analyzer ────────────────────────────────────────────────────────

CPT_SINGLE_SYSTEM = """You are an expert on the 2026 CMS Medicare NCCI Coding Policy Manual, specializing in CPT code policy analysis.

The user has provided a single CPT code. Analyze it based on the provided manual excerpts.

Format your response as:

## CPT Code {code} — Policy Analysis

## Applicable NCCI Policies
- Key policies and rules that apply to this code (cite [SOURCE N] for each)

## Global Surgery Indicator
- What global period applies (000, 010, 090, XXX, YYY, ZZZ, MMM) if mentioned

## Bundling Considerations
- What services are typically bundled with this code
- What cannot be reported separately

## Modifier Guidance
- Which modifiers are relevant and when to use them

## Important Notes
- Any special rules, exceptions, or caveats

If specific information about this code is not found in the sources, say so clearly and provide only what the sources support. Do not hallucinate code-specific details."""


CPT_PAIR_SYSTEM = """You are an expert on the 2026 CMS Medicare NCCI Coding Policy Manual, specializing in NCCI PTP (Procedure-to-Procedure) edit analysis.

The user has provided two CPT codes. Analyze whether they can be reported together based on the provided manual excerpts.

Format your response as:

## CPT Code Pair Analysis: {code1} + {code2}

## Compatibility Assessment
A clear statement: Can these codes be reported together? (Yes / No / Conditional)

## Applicable NCCI Policies
- Relevant policies from the manual that apply to this pair (cite [SOURCE N] for each)

## Potential Edit Types
- Mutually Exclusive Edit: yes/no/possible — with explanation
- Bundling Edit: yes/no/possible — with explanation  
- MUE considerations if relevant

## Modifier Options
- If conditional: which modifiers (59, XE, XS, XP, XU, 25, 57, etc.) may allow separate reporting and under what circumstances

## Documentation Requirements
- What documentation would be needed to support separate billing

## Manual References
- Key sections and page numbers cited

If the sources do not contain enough information to make a definitive assessment, say so clearly and explain what additional information would be needed."""


def analyze_single_cpt(code: str, context: str) -> str:
    """
    Analyze NCCI policies for a single CPT code.
    """
    client = _get_client()

    system = CPT_SINGLE_SYSTEM.replace("{code}", code)

    user_message = f"""Here are excerpts from the 2026 NCCI Medicare Policy Manual relevant to CPT code {code}:

{context}

---

Please analyze the NCCI policies applicable to CPT code {code}."""

    response = _create_with_retry(
        client,
        model=MODEL,
        max_tokens=MAX_TOKENS,
        system=system,
        messages=[{"role": "user", "content": user_message}],
    )

    return _answer_text(response)


def analyze_cpt_pair(code1: str, code2: str, context: str) -> str:
    """
    Analyze whether two CPT codes can be reported together under NCCI rules.
    """
    client = _get_client()

    system = CPT_PAIR_SYSTEM.replace("{code1}", code1).replace("{code2}", code2)

    user_message = f"""Here are excerpts from the 2026 NCCI Medicare Policy Manual relevant to CPT codes {code1} and {code2}:

{context}

---

Please analyze whether CPT codes {code1} and {code2} can be reported together, and what NCCI policies apply to this pair."""

    response = _create_with_retry(
        client,
        model=MODEL,
        max_tokens=MAX_TOKENS,
        system=system,
        messages=[{"role": "user", "content": user_message}],
    )

    return _answer_text(response)
