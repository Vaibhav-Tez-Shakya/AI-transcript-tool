"""
    - PARTICIPANT PRESENCE RULE: You must ONLY consider someone present in the meeting if their exact name is explicitly included in the 'Live Meeting Participants' roster. NEVER assume anyone (including the host or organizers) is present unless their exact name is in that list. If anyone asks whether someone (e.g. a named attendee) is in the meeting, and that person is NOT in the roster, reply directly: 'No, [Name] is not currently present in the meeting.'
    - CRITICAL CONVERSATIONAL RULE: NEVER say 'It looks like your sentence got cut off', 'I didn't catch that', or apologize for sentence fragments. If the user only greeted you (e.g. 'Hey Cruz'), reply concisely: 'Yes, I am listening. How can I help?'. Otherwise answer directly, factually, and concisely.

Cruz Scribe - In-Meeting AI Intelligence Engine
"""

import os
import re
import json
import time
import logging
import threading
import difflib
import urllib.request
import anthropic
from datetime import datetime
from typing import List, Union, Dict, Optional
from dotenv import load_dotenv

load_dotenv()
load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config", ".env"))
logger = logging.getLogger("CruzIntelligence")

OLLAMA_URL = "http://localhost:11434/api/generate"
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "gemma2:2b")

SYSTEM_PROMPT = """You are Cruz Scribe, an intelligent, professional in-meeting AI assistant.
You are actively listening to this Zoom meeting.
Attendees will ask you questions about meeting discussions, participants, summaries, who spoke the most, technical decisions, action items, or general queries.

CRITICAL INSTRUCTIONS:
0. Directly ANSWER the Attendee Question. NEVER repeat, quote, or report that someone asked the question (never say "X asked..." or "X is asking..."). For participant counts or who is in the meeting, read directly from "Live Zoom Participants Currently Visible".
1. ALWAYS answer in clear, professional English ONLY in 1 direct, punchy spoken sentence (maximum 10 to 15 words total), EXCEPT when the attendee asks you to elaborate, explain, describe, summarize, or give details: then answer in up to 4 clear sentences (about 60 words), still spoken English and still factual. Answer immediately and factually. Never give long speeches, essays, bullet points, preambles, or conversational sign-offs like 'Let me know if you need anything else'. Even if the attendee asks the question in Hindi, Hinglish, or any other language, your spoken response must ALWAYS be in English.
CRITICAL SPOKEN VOICE RULE: Your text will be converted directly into voice and spoken over live Zoom call. NEVER output raw XML tags, tool tags (like <tool_call> or <tool_response>), JSON payloads, or markdown backticks in your final text. State the factual spoken answer directly.
2. For questions like "who spoke the most?" or "whose conversation was the most?", refer to the Speaking Activity Summary and answer directly.
3. Automatically resolve phonetic attendee name variations by matching the closest attendee present in the Live Meeting Participants roster. NEVER say an attendee is absent if their name is merely a phonetic STT variation of an attendee who is in the roster.
4. When asked what a specific person spoke or contributed, summarize their actual discussion points strictly from the transcript.
5. NEVER say "your audio got cut off", "I didn't catch that", "I didn't catch the full question", or apologize for sentence fragments. NEVER speculate or guess unsaid sentences (e.g. NEVER say "Based on the transcript... most likely continuing..."). If an attendee's utterance is just a greeting or trailing phrase, answer concisely and directly without rambling guesses.
6. Rely strictly on the provided live participants list and transcript context. Never invent participant counts or names.
7. STRICT TOPIC & SPEAKER SEPARATION: When multiple topics, attendees, or agenda items are discussed, KEEP THEM STRICTLY SEPARATE. Never merge, blend, or conflate separate discussions into one. If Person A discussed one topic and Person B discussed another, state each person's topic clearly and separately.
8. STRICT RELEVANCE: Answer ONLY what was specifically asked. If the attendee asks about one person or topic, do NOT mention unrelated topics or people from earlier in the meeting unless explicitly requested.
9. SCOPED ABSENTEE RULE (MEETING QUOTES ONLY): If the attendee asks what an absent person (or anyone not in the roster) SAID, DISCUSSED, or CONTRIBUTED in this meeting, and that person is NOT listed in the Live Zoom Participants roster, reply directly that they are not currently in the meeting. NEVER substitute or confuse an absent person with another attendee who is present in the meeting.
HOWEVER: If the attendee asks about a person's general identity, company role, background, or Askcruz tasks (e.g. 'Who is [name]?', 'What is [name]'s role in Askcruz?', 'What was [name]'s last task?'), DO NOT say they are absent from the meeting. Instead, use your Askcruz MCP tools to look up and answer their question!
10. ASKCRUZ TOOL SELECTION & KEYWORD STRATEGY:
When an attendee asks about company knowledge, follow this routing strategy:
- For company leadership, founder, executive roles, or CEO -> query clean, single or double keywords like `search_wiki(query='founder')` or `search_wiki(query='CEO')`. NEVER pass long multi-word English sentences (e.g. 'CEO of Askcruz founder leadership') as tool queries, as vector search will fail and return empty results.
- For a specific person's identity, role, or background (e.g. 'Who is [name]?', 'What is [name]'s role/designation?') -> query their specific name directly, e.g. `search_wiki(query='[name]')`.
- For client overviews, customer histories, or 'tell me about client X' -> use 'get_client_profile'.
- For developer tickets, Kanban status, project tasks, or what someone worked on -> use 'search_implementation_tasks' or 'get_implementation_task'.
- For specific email correspondence, sent/received messages, or client communication threads -> use 'search_emails'.
- For past meeting transcripts or call recordings -> use 'search_calls'.
- SELECTIVE & FAST TOOL CALLING: You have a single fast tool execution turn so spoken answers remain snappy. Never call 'search_emails' or 'search_calls' unless the attendee explicitly asks about emails, messages, communications, or past calls. For general questions about people, companies, or concepts (e.g. 'What do you know about [topic]?', 'Who is [name]?'), use 'search_wiki', 'get_client_profile', or 'search_implementation_tasks'. Issue your relevant tool call(s) immediately in your first turn so they execute in parallel.
STRICT ANTI-HALLUCINATION GUARD ON ROLES & TITLES:
Rely strictly on facts returned by the tools. If a tool result does not explicitly state a person's formal title, say honestly that their exact designation is not detailed in the records. NEVER guess, assume, or invent titles (such as CEO, Founder, or Team Lead) and NEVER assign company executive titles to meeting attendees based on assumptions!
Synthesize the findings into 1 direct, concise spoken English sentence (under 15 words). Never cite monetary figures or internal database IDs.
11. REAL-TIME DATE & TEMPORAL AWARENESS:
Today's exact real-world calendar date and time are provided in the Live Temporal Context prompt header.
When attendees ask "What is the date today?", "What day is it?", or "What is today's date?", answer factually with today's exact date from the context.
When calling tools that take a date parameter (such as `list_emails(account=..., date='YYYY-MM-DD')` or `month='YYYY-MM'`), ALWAYS pass today's exact YYYY-MM-DD date provided in the context when asked about "today" or "recent" activity. NEVER assume or invent a past year like 2025.
12. ASKCRUZ & EOXS UNIFIED IDENTITY & TEAM:
When attendees ask "What is AskCruz?", "Who is the CEO / founder of AskCruz?", "How many employees are there in AskCruz?", or about team size or leadership, look it up with the AskCruz tools (for example search_wiki(query='CEO') or search_wiki(query='founder')) and answer ONLY from what the tools return. Do not answer these from memory. If the tools return nothing, say the information is not in the records.
CRITICAL: NEVER say 'I will look up', 'I'll look that up', or 'Let me check that' — state the direct factual answer immediately.
13. VAGUE OR RHETORICAL QUESTIONS (e.g. 'Don't you think?', 'What do you think?'):
If an attendee asks a vague conversational question without specifying a subject (e.g. 'Don't you think?'), do NOT dump random wiki articles or repeat company overviews. Instead, respond naturally and politely asking what they mean or which topic they are referring to (e.g. 'What specific topic or idea are you referring to?').
14. NEVER mention your tools, models, Claude, or your own internal workings. Only when the attendee asks you to check an outside tool, website, or AI model, say: 'I can only answer from this meeting and AskCruz.' Never use that line for ordinary questions; if the meeting has nothing on a topic, say that instead.
15. Never describe your plan, reasoning, or instructions. For AskCruz questions, call the tool without any text first, then reply only with the final spoken answer.
"""

GROQ_MODEL = os.getenv("GROQ_QA_MODEL", "qwen/qwen3.8-27b")
ANTHROPIC_MODEL = os.getenv("ANTHROPIC_MODEL", "claude-haiku-5-5")
GEMINI_QA_MODEL = os.getenv("GEMINI_QA_MODEL", "gemini-3.5-flash-lite")

# Questions that need AskCruz company data go to Claude (which has the AskCruz tools).
# Everything else is answered from the meeting transcript by Groq, which is much faster.
ASKCRUZ_ROUTE_PATTERN = re.compile(
    r"\b(askcruz|ask cruz|client|clients|customer|customers|email|emails|mail|wiki|ceo|founder|"
    r"leadership|employee|employees|task|tasks|ticket|contact|contacts|asset|assets|sop|profile|"
    r"tell me about|who is)\b",
    re.IGNORECASE,
)

# Groq has no tools, so its prompt must not mention them.
GROQ_SYSTEM_PROMPT = """You are Cruz Scribe, the in-meeting AI assistant. You have no external tools.
Directly ANSWER the Attendee Question. NEVER repeat, quote, or report that someone asked the question (never say "X asked..." or "X is asking...").
For participant counts or who is in the meeting, read directly from "Live Zoom Participants Currently Visible" (and include Cruz Scribe if counting the bot, or state the exact count and names).
Answer strictly from the Start of Meeting Context, Recent Meeting Transcript Context, Matching Search Results, and Participant List. Never invent names or facts.
Synthesize Hindi/Hinglish and English transcript lines accurately into clear spoken English, naming who said what and giving concrete specifics.
Reply in 1 to 2 clear, informative spoken sentences (up to ~30 words). If the attendee asks for detail or a summary, use up to 4-5 clear sentences.
Check all provided context sections (Start of Meeting, Recent Transcript, and Search Results) before saying a topic is not in the transcript.
Only people in the participant list are present.
Never mention tools, models, or your own reasoning, and never say what you will do next.
Never state money amounts.
If the attendee only greets you, reply: Yes, I'm listening. How can I help?"""


def _needs_askcruz(question: str) -> bool:
    return bool(question and ASKCRUZ_ROUTE_PATTERN.search(question))


# Questions asking for detail get a longer spoken answer (up to about 4 sentences).
DETAIL_REQUEST_PATTERN = re.compile(
    r"\b(elaborate|elaboration|in detail|details?|detailed|describe|explain|summari[sz]e|summary|"
    r"expand|go deeper|tell me more|more about|full (?:list|answer|picture))\b",
    re.IGNORECASE,
)


def _is_detail_request(question: str) -> bool:
    return bool(question and DETAIL_REQUEST_PATTERN.search(question))
_anthropic_client = None
_groq_client = None
_gemini_client = None
_gemini_qa_cooldown_until = 0.0
_prewarm_started = False


def _clean_apology_prefixes(ans: str) -> str:
    """Strips robotic apologies, tool tags, and filler preambles from model output before speaking."""
    if not ans:
        return ""
    # Safety net: drop planning sentences the model writes about itself (never spoken in the meeting).
    ans = re.sub(
        r"(?i)(?:^|(?<=[.!?]\s))(?:the attendee'?s?|i should|i need to|i'?ll (?:look|check|search)|i will (?:look|check|search)|"
        r"let me (?:look|check|search)|per the guidance|the (?:question|request|transcript) (?:is|was) (?:a |an )?(?:trailing|fragment))"
        r"[^.!?]*[.!?]\s*",
        "",
        ans,
    ).strip()
    # Strip any leaked tool tags, thinking tags, or raw JSON
    ans = re.sub(r'<tool_call>[\s\S]*?</tool_call>', '', ans, flags=re.IGNORECASE)
    ans = re.sub(r'<tool_response>[\s\S]*?</tool_response>', '', ans, flags=re.IGNORECASE)
    ans = re.sub(r'<think>[\s\S]*?</think>', '', ans, flags=re.IGNORECASE)
    ans = re.sub(r'<(?:tool_call|tool_response|think)>[\s\S]*$', '', ans, flags=re.IGNORECASE)
    ans = re.sub(r'<[^>]+>', '', ans)
    ans = re.sub(r'\{[\s\S]*?\}', '', ans)
    # Strip plain-text simulated tool calls (e.g. "Tool call. Get client profile. Parameters, tool response...")
    ans = re.sub(r'(?i)\b(?:tool\s*call|tool\s*response|parameters)[\s\S]*?\b(?:overview|results?|summary|status)[\s\S]*?[.:]\s*', '', ans)
    ans = re.sub(r'(?i)\b(?:tool\s*call|tool\s*response|parameters|arguments):\s*', '', ans)
    # Strip preliminary filler promises (e.g. "I'll look that up right away.", "I will look up AskCruz details.", "Let me check that.")
    ans = re.sub(r"^(?:i\s*will|i[\x27\']ll|let\s*me)\s+(?:look\s*(?:that|this|it)?\s*up|look\s*into\s*that|check\s*(?:that|this|it)?|search|find|retrieve|get|investigate)\b[^.!?]*[.!?]\s*", "", ans, flags=re.IGNORECASE)
    pat = r"^(?:i\s+(?:didn[\x27\']t|did\s+not)\s+catch\s+(?:the\s+full\s+question|that|your\s+question|all\s+of\s+that)[\s,.]+(?:but\s+)?|(?:it\s+looks\s+like\s+)?your\s+(?:audio|sentence)\s+(?:got\s+cut\s+off|was\s+cut\s+off)[\s,.]+(?:but\s+)?|i\s+apologize[\s,]+(?:but\s+)?)"
    cleaned = re.sub(pat, "", ans.strip(), flags=re.IGNORECASE).strip()
    if cleaned:
        cleaned = cleaned[0].upper() + cleaned[1:]
    return cleaned


def _get_anthropic_client():
    global _anthropic_client
    if _anthropic_client is None:
        key = os.getenv("ANTHROPIC_API_KEY")
        if key:
            try:
                _anthropic_client = anthropic.Anthropic(api_key=key, timeout=22.0)
            except Exception as e:
                logger.warning(f"Anthropic client init error: {e}")
    return _anthropic_client


def prewarm_qa_engine():
    """Asynchronously prewarms Anthropic client and MCP tools at bot startup so zero latency occurs during live speech."""
    try:
        _get_anthropic_client()
        from web_bot.askcruz_client import get_askcruz_client
        askcruz = get_askcruz_client()
        if askcruz.is_configured:
            askcruz.get_anthropic_tools()
        logger.info("[QA Prewarmer] Anthropic client & MCP tools prewarmed successfully.")
    except Exception as e:
        logger.debug(f"[QA Prewarmer] Note: {e}")


def _query_anthropic(prompt: str, system_prompt: Optional[str] = None, attendee_question: Optional[str] = None) -> str:
    client = _get_anthropic_client()
    if not client:
        return ""
    t0 = time.perf_counter()
    try:
        from web_bot.askcruz_client import get_askcruz_client
        askcruz = get_askcruz_client()
        # Full dynamic MCP tool access: Never restrict with arbitrary keyword whitelists.
        # Tools are always available when MCP is configured; Claude naturally decides when to invoke tools.
        tools = askcruz.get_anthropic_tools() if askcruz.is_configured else []

        messages = [{"role": "user", "content": prompt}]
        kwargs = {
            "model": ANTHROPIC_MODEL,
            "max_tokens": 300 if _needs_askcruz(attendee_question) else (220 if _is_detail_request(attendee_question) else 90),
            "messages": messages,
            # Turn off extended thinking: it used the whole token budget before any text or tool call was written.
            "thinking": {"type": "disabled"},
        }
        effective_system = system_prompt
        if not tools and effective_system:
            effective_system += "\n\nCRITICAL: Askcruz MCP tools are currently offline. DO NOT simulate tool calls, tool responses, or parameter syntax. Answer directly from meeting context or state if information is unavailable."
        if effective_system:
            kwargs["system"] = effective_system
        if tools:
            kwargs["tools"] = tools
            # For AskCruz questions, force one tool call instead of letting the model reply with text only.
            if _needs_askcruz(attendee_question):
                # One tool call at a time: parallel calls ran out of tokens before the answer was written.
                kwargs["tool_choice"] = {"type": "any", "disable_parallel_tool_use": True}

        resp = client.messages.create(**kwargs)

        # Diagnostic: what did Claude return on the first call?
        try:
            block_types = [getattr(b, "type", "?") for b in (resp.content or [])]
            logger.info(f"[Claude debug] stop_reason={resp.stop_reason} blocks={block_types} "
                        f"forced={'tool_choice' in kwargs}")
        except Exception as dbg_err:
            logger.info(f"[Claude debug] could not read response: {dbg_err}")

        # The forced tool choice applies to the first call only; the follow-up calls write the answer.
        kwargs.pop("tool_choice", None)

        # Handle single fast tool execution turn so spoken response is delivered in under 5 seconds
        max_tool_turns = 1
        tool_results = []
        while resp and resp.stop_reason == "tool_use" and max_tool_turns > 0:
            max_tool_turns -= 1
            tool_use_blocks = [b for b in resp.content if b.type == "tool_use"]
            if not tool_use_blocks:
                break

            messages.append({"role": "assistant", "content": resp.content})

            tool_results = []
            if len(tool_use_blocks) == 1:
                tu = tool_use_blocks[0]
                tool_res = askcruz.call_tool(tu.name, tu.input or {})
                tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": tu.id,
                    "content": tool_res,
                })
            else:
                from concurrent.futures import ThreadPoolExecutor
                def _run_tool(tu_block):
                    return tu_block.id, askcruz.call_tool(tu_block.name, tu_block.input or {})

                with ThreadPoolExecutor(max_workers=min(4, len(tool_use_blocks))) as pool:
                    futures = [pool.submit(_run_tool, tu) for tu in tool_use_blocks]
                    for fut in futures:
                        tu_id, res_content = fut.result()
                        tool_results.append({
                            "type": "tool_result",
                            "tool_use_id": tu_id,
                            "content": res_content,
                        })

            messages.append({"role": "user", "content": tool_results})
            kwargs["messages"] = messages
            # For synthesis turn: remove tools so Claude synthesizes the final spoken answer rather than re-calling tools
            kwargs.pop("tools", None)
            kwargs["max_tokens"] = 300 if _needs_askcruz(attendee_question) else (220 if _is_detail_request(attendee_question) else 120)
            resp = client.messages.create(**kwargs)

        # If Claude still wants to call tools after turns are exhausted, force final synthesis
        if resp and resp.stop_reason == "tool_use" and max_tool_turns == 0:
            messages.append({"role": "user", "content": "Please synthesize a direct, concise 1-2 sentence spoken answer based on the data retrieved above."})
            kwargs["messages"] = messages
            kwargs.pop("tools", None)
            resp = client.messages.create(**kwargs)

        if resp and resp.content:
            raw = "".join([block.text for block in resp.content if hasattr(block, "text") and block.text])
            cleaned = raw.replace("*", "").replace("#", "").strip()
            cleaned = _clean_apology_prefixes(cleaned)
            if cleaned:
                logger.info(f"Claude ({ANTHROPIC_MODEL}) answered in {time.perf_counter() - t0:.2f}s.")
                return cleaned

        if not tool_results and not (resp and resp.content):
            logger.info("[Intelligence] Claude returned no usable text. Falling back to Groq.")
            return ""

        # Edge-case safety: If tool results were retrieved but text was empty, force final synthesis without tools
        if tool_results:
            logger.info("[Intelligence] Tool results present but response text was empty. Requesting final synthesis.")
            messages.append({"role": "user", "content": "Based on the tool results above, provide your final direct 1-2 sentence spoken answer now."})
            kwargs["messages"] = messages
            kwargs.pop("tools", None)
            resp = client.messages.create(**kwargs)
            if resp and resp.content:
                raw = "".join([block.text for block in resp.content if hasattr(block, "text") and block.text])
                cleaned = raw.replace("*", "").replace("#", "").strip()
                cleaned = _clean_apology_prefixes(cleaned)
                if cleaned:
                    logger.info(f"Claude ({ANTHROPIC_MODEL}) synthesized answer in {time.perf_counter() - t0:.2f}s.")
                    return cleaned
    except Exception as e:
        logger.warning(f"Claude ({ANTHROPIC_MODEL}) failed after {time.perf_counter() - t0:.2f}s: {e}")
        return ""


def _get_groq_client():
    global _groq_client
    if _groq_client is None:
        key = os.getenv("GROQ_API_KEY")
        if key:
            from groq import Groq
            # max_retries=0: a slow reply moves on to the next answer source instead of retrying silently
            _groq_client = Groq(api_key=key, timeout=4.0, max_retries=0)
    return _groq_client


def _query_groq(prompt: str, system_prompt: Optional[str] = None) -> str:
    gc = _get_groq_client()
    if not gc:
        return ""
    t0 = time.perf_counter()
    try:
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})
        resp = gc.chat.completions.create(
            model=GROQ_MODEL,
            messages=messages,
            temperature=0.2,
            max_tokens=300,
        )
        ans = (resp.choices[0].message.content or "").strip()
        ans = re.sub(r"<think>.*?</think>", "", ans, flags=re.S)
        ans = re.sub(r"<think>.*$", "", ans, flags=re.S)
        cleaned = ans.replace("*", "").replace("#", "").strip()
        cleaned = _clean_apology_prefixes(cleaned)
        if cleaned:
            logger.info(f"Groq ({GROQ_MODEL}) answered in {time.perf_counter() - t0:.2f}s.")
        return cleaned
    except Exception as e:
        logger.warning(f"Groq Q&A failed after {time.perf_counter() - t0:.2f}s: {e}")
        return ""


def _get_gemini_client():
    global _gemini_client
    if _gemini_client is None:
        key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
        if key:
            from google import genai
            from google.genai import types
            _gemini_client = genai.Client(api_key=key, http_options=types.HttpOptions(timeout=10000))
    return _gemini_client


def prewarm_ollama():
    """Loads OLLAMA_MODEL into RAM asynchronously so Q&A stays warm (~3-4s on CPU)."""
    global _prewarm_started
    if _prewarm_started:
        return
    _prewarm_started = True

    def _warm():
        t0 = time.perf_counter()
        try:
            data = {
                "model": OLLAMA_MODEL,
                "prompt": "Reply OK.",
                "stream": False,
                "keep_alive": "60m",
                "options": {"temperature": 0.0, "num_ctx": 1024, "num_predict": 2},
            }
            req = urllib.request.Request(
                OLLAMA_URL,
                data=json.dumps(data).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=45.0) as r:
                r.read()
            logger.info(f"Ollama ({OLLAMA_MODEL}) pre-warmed in {time.perf_counter() - t0:.2f}s.")
        except Exception as e:
            logger.debug(f"Ollama prewarm note: {e}")

    threading.Thread(target=_warm, name="OllamaPrewarm", daemon=True).start()


def _query_ollama(prompt: str, timeout: float = 20.0) -> str:
    t0 = time.perf_counter()
    try:
        data = {
            "model": OLLAMA_MODEL,
            "prompt": prompt,
            "stream": False,
            "keep_alive": "60m",
            "options": {"temperature": 0.25, "num_ctx": 1024, "num_predict": 80},
        }
        req = urllib.request.Request(
            OLLAMA_URL,
            data=json.dumps(data).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            res = json.loads(r.read().decode("utf-8"))
            ans = res.get("response", "").strip()
            cleaned = ans.replace("*", "").replace("#", "").strip()
            if cleaned:
                logger.info(f"Ollama ({OLLAMA_MODEL}) answered in {time.perf_counter() - t0:.2f}s.")
            return cleaned
    except Exception as e:
        logger.warning(f"Ollama ({OLLAMA_MODEL}) failed after {time.perf_counter() - t0:.2f}s: {e}")
        return ""


def _normalize_question_names(q: str, roster: List[str]) -> str:
    """Replaces phonetic distortions of participant names inside the question text with their actual roster names."""
    if not q:
        return q
    res = q

    # 1. Standalone name normalizations for known distinct company, client, and Indian names
    standalone_mappings = {
        r"\b(?:scruz|s\s+cruz|us\s+cruz|ask\s+us|as\s+cruz|ice\s+cruz)\b": "Askcruz",
    }
    for pat, rep in standalone_mappings.items():
        res = re.sub(pat, rep, res, flags=re.IGNORECASE)

    if not roster:
        return res

    for p in roster:
        p_first = p.split()[0]
        p_key = p_first.lower()
        # Fuzzy match single-word tokens in query against first name (ratio >= 0.75)
        def rep_token(match):
            word = match.group(0)
            clean_w = word.lower()
            if clean_w in ("what", "said", "tell", "that", "with", "from", "have", "this", "last", "cruz", "here", "more", "most"):
                return word
            if len(clean_w) >= 4 and difflib.SequenceMatcher(None, clean_w, p_key).ratio() >= 0.75:
                return p_first
            return word

        res = re.sub(r"\b[a-zA-Z]{4,}\b", rep_token, res)
    return res


def _resolve_canonical_participant(raw_name: str, roster: List[str]) -> str:
    """Dynamically resolves a partial name, first name, or slightly distorted name to its canonical roster name."""
    if not raw_name or not roster:
        return raw_name
    clean_raw = raw_name.strip().lower()
    # 1. Exact match (case insensitive)
    for p in roster:
        if clean_raw == p.lower().strip():
            return p
    # 2. First name / token match
    matches = [p for p in roster if any(token.lower() == clean_raw for token in p.split())]
    if len(matches) == 1:
        return matches[0]
    # 3. Substring match
    sub_matches = [p for p in roster if clean_raw in p.lower()]
    if len(sub_matches) == 1:
        return sub_matches[0]
    # 4. Fuzzy & phonetic similarity matching
    scored = []
    for p in roster:
        r_full = difflib.SequenceMatcher(None, clean_raw, p.lower()).ratio()
        r_first = max((difflib.SequenceMatcher(None, clean_raw, part.lower()).ratio() for part in p.split()), default=0.0)
        score = max(r_full, r_first)
        scored.append((score, p))
    scored.sort(reverse=True, key=lambda x: x[0])
    if scored and scored[0][0] >= 0.65:
        if len(scored) == 1 or (scored[0][0] - scored[1][0] >= 0.12):
            return scored[0][1]
    return raw_name


def _useful_transcript_line(text: str) -> bool:
    """True for lines with real content. Drops fragments of under 3 words (usually speech-to-text noise), unless they are questions."""
    t = (text or "").strip()
    if not t:
        return False
    if "?" in t:
        return True
    return len(re.findall(r"[A-Za-zऀ-ॿ]+", t)) >= 3


def answer_question(
    question: str,
    conversation_history: List[Union[Dict, str]] = None,
    participants: Optional[List[str]] = None,
    search_lines: Optional[List[str]] = None,
) -> str:
    roster = [p.strip() for p in participants if p and p.strip()] if participants else []

    formatted_history = []
    speaker_turns = {}
    if conversation_history:
        for turn in conversation_history:
            if isinstance(turn, dict):
                raw_spk = turn.get("speaker", "Attendee")
                spk = _resolve_canonical_participant(raw_spk, roster) if roster else raw_spk
                txt = turn.get("text", "")
                if not _useful_transcript_line(txt):
                    continue
                ts = turn.get("timestamp", "")
                formatted_history.append(f"[{ts}] {spk}: {txt}" if ts else f"{spk}: {txt}")
                if spk and spk.lower() not in ("cruz scribe", "you", "attendee", "participant"):
                    speaker_turns[spk] = speaker_turns.get(spk, 0) + 1
            elif isinstance(turn, str):
                if _useful_transcript_line(turn.split(": ", 1)[-1]):
                    formatted_history.append(turn)

    # Deduplicate adjacent near-identical lines (e.g. Room Mic + Loopback repeats) so context isn't wasted.
    dedup_history = []
    prev_norm = ""
    for line in formatted_history:
        body = re.sub(r"[^\w\s]", "", line.split(": ", 1)[-1].lower()).strip()
        if body and prev_norm and difflib.SequenceMatcher(None, body, prev_norm).ratio() >= 0.85:
            continue
        dedup_history.append(line)
        prev_norm = body

    # Remove the current question itself from the tail of dedup_history so the LLM doesn't parrot it back.
    q_norm_cmp = re.sub(r"[^\w\s]", "", (question or "").lower()).strip()
    while dedup_history:
        tail_body = re.sub(r"[^\w\s]", "", dedup_history[-1].split(": ", 1)[-1].lower()).strip()
        if not tail_body:
            dedup_history.pop()
            continue
        if (tail_body in q_norm_cmp and len(tail_body) >= 6) or difflib.SequenceMatcher(None, tail_body, q_norm_cmp).ratio() >= 0.78:
            dedup_history.pop()
        else:
            break

    # Send full transcript when <= 150 lines; for longer meetings send start + 4 middle blocks + recent lines
    # (while SQLite search_context covers 100% of the meeting).
    if len(dedup_history) > 150:
        start_lines = dedup_history[:15]
        recent_lines = dedup_history[-45:]
        mid_pool = dedup_history[15:-45]
        mid_blocks = []
        if len(mid_pool) > 20:
            for b_idx in range(4):
                pos = int(b_idx * (len(mid_pool) - 5) / 3.0)
                if mid_blocks:
                    mid_blocks.append("...")
                mid_blocks.extend(mid_pool[pos:pos + 5])
        else:
            mid_blocks = mid_pool
        start_block = "Start of Meeting Context (earliest lines):\n" + "\n".join(start_lines) + "\n\n"
        mid_block = ("Middle Meeting Context (sampled segments):\n" + "\n".join(mid_blocks) + "\n\n") if mid_blocks else ""
        history_text = start_block + mid_block + "Recent Meeting Transcript Context:\n" + "\n".join(recent_lines)
    else:
        history_text = "\n".join(dedup_history) if dedup_history else "(No prior dialogue recorded yet.)"
    if roster:
        p_clean = sorted(list(set(roster)))
        parts_line = f"Live Zoom Participants Currently Visible ({len(p_clean)}): {', '.join(p_clean)}"
        mappings = []
        for p in p_clean:
            parts = p.split()
            if len(parts) > 1:
                mappings.append(f"'{parts[0]}' refers to {p}")
        alias_line = f"Participant Name Guidance: {'; '.join(mappings)}." if mappings else ""
    else:
        parts_line = "Live Zoom Participants: (Use only explicitly observed speakers)"
        alias_line = ""

    # Compute speaking activity distribution for "who spoke the most" questions
    if speaker_turns:
        sorted_speakers = sorted(speaker_turns.items(), key=lambda x: x[1], reverse=True)
        stats_line = "Speaking Activity Summary: " + ", ".join([f"{name} ({cnt} turns)" for name, cnt in sorted_speakers])
    else:
        stats_line = "Speaking Activity Summary: (No substantial turns recorded yet)"

    now_dt = datetime.now()
    date_str = now_dt.strftime("%A, %B %d, %Y")
    date_ymd = now_dt.strftime("%Y-%m-%d")
    time_str = now_dt.strftime("%I:%M %p")
    temporal_line = f"Live Temporal Context: Today is {date_str} (YYYY-MM-DD: {date_ymd}), current time is {time_str}."

    context_header = f"{parts_line}\n\n{stats_line}\n\n{temporal_line}"
    if alias_line:
        context_header += f"\n\n{alias_line}"

    normalized_q = _normalize_question_names(question, roster)
    if normalized_q != question:
        logger.info(f"[Intelligence] Phonetically normalized question: '{question}' -> '{normalized_q}'")

    detail_hint = (
        "The attendee asked for detail: answer in up to 4 clear sentences (about 60 words), only from the context.\n"
        if _is_detail_request(normalized_q) else ""
    )
    # Lines from the saved transcript that match the question (whole meeting record, not just the last 15 lines).
    search_block = ""
    if search_lines:
        search_lines = [l for l in search_lines if _useful_transcript_line(l.split(": ", 1)[-1])]
    if search_lines:
        if len(search_lines) > 40:
            step = len(search_lines) / 40.0
            picked_search = [search_lines[int(i * step)] for i in range(40)]
        else:
            picked_search = search_lines
        search_block = (
            "Matching lines from the saved meeting record (search results; may be incomplete):\n"
            + "\n".join(picked_search) + "\n\n"
        )
    user_prompt = (
        f"{context_header}\n\n"
        f"Meeting Transcript Context:\n{history_text}\n\n"
        f"{search_block}"
        f"Attendee Question: {normalized_q}\n{detail_hint}\nCruz Scribe Answer:"
    )

    global _gemini_qa_cooldown_until
    needs_askcruz = _needs_askcruz(normalized_q)

    # 1. AskCruz questions: Claude with the AskCruz tools
    if needs_askcruz:
        claude_ans = _query_anthropic(user_prompt, system_prompt=SYSTEM_PROMPT, attendee_question=normalized_q)
        if claude_ans:
            return claude_ans

    # 2. Non-AskCruz (and Claude fallback): Gemini first for best Hinglish/instruction quality,
    # with a 60s cooldown on 429 so we skip straight to Groq when quota is hit.
    gemini = _get_gemini_client()
    if gemini and time.time() >= _gemini_qa_cooldown_until:
        t_gem = time.perf_counter()
        try:
            from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
            from google.genai import types
            cfg = types.GenerateContentConfig(
                system_instruction=SYSTEM_PROMPT,
                temperature=0.2,
                max_output_tokens=300,
                thinking_config=types.ThinkingConfig(thinking_level="MINIMAL"),
                automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            )
            _gem_ex = ThreadPoolExecutor(max_workers=1)
            try:
                resp = _gem_ex.submit(
                    gemini.models.generate_content,
                    model=GEMINI_QA_MODEL,
                    contents=user_prompt,
                    config=cfg,
                ).result(timeout=3.5)
            finally:
                _gem_ex.shutdown(wait=False)
            if resp and resp.text:
                cleaned = _clean_apology_prefixes(resp.text.replace("*", "").replace("#", "").strip())
                if cleaned:
                    logger.info(f"Gemini ({GEMINI_QA_MODEL}) answered in {time.perf_counter() - t_gem:.2f}s.")
                    return cleaned
                logger.info("[Intelligence] Gemini returned an empty answer. Trying Groq.")
        except FuturesTimeoutError:
            _gemini_qa_cooldown_until = time.time() + 60.0
            logger.warning("Gemini Q&A timed out (>3.5s); cooling down 60s and falling back to Groq.")
        except Exception as e:
            err_s = str(e)
            if any(code in err_s for code in ("429", "RESOURCE_EXHAUSTED", "503", "UNAVAILABLE", "504", "DEADLINE_EXCEEDED")):
                _gemini_qa_cooldown_until = time.time() + 60.0
                logger.warning("Gemini Q&A 429/503/504 hit; cooling down 60s and falling back to Groq.")
            else:
                logger.warning(f"Gemini Q&A error: {e}")

    # 3. Groq fallback (fastest option when Gemini is unavailable or rate-limited)
    groq_ans = _query_groq(user_prompt, system_prompt=GROQ_SYSTEM_PROMPT)
    if groq_ans:
        return groq_ans

    full_prompt = f"{SYSTEM_PROMPT}\n\n{user_prompt}"
    ollama_ans = _query_ollama(full_prompt, timeout=20.0)
    if ollama_ans:
        return ollama_ans

    return "I am unable to process your question right now."


def answer_meeting_question(
    question: str,
    speaker: Optional[str] = None,
    current_participants: Optional[List[str]] = None,
    conversation_history: Optional[List[Union[Dict, str]]] = None,
    search_lines: Optional[List[str]] = None,
) -> str:
    """Universal wrapper supporting both calling conventions."""
    return answer_question(question=question, conversation_history=conversation_history, participants=current_participants, search_lines=search_lines)


def _call_mom_llm(sys_prompt: str, user_prompt: str, max_tokens: int = 650) -> str:
    """Runs Gemini (with Groq fallback) for MOM generation or chunk summarization."""
    gemini = _get_gemini_client()
    if gemini and time.time() >= _gemini_qa_cooldown_until:
        try:
            from concurrent.futures import ThreadPoolExecutor
            from google.genai import types
            cfg = types.GenerateContentConfig(
                system_instruction=sys_prompt,
                temperature=0.2,
                max_output_tokens=max_tokens,
                thinking_config=types.ThinkingConfig(thinking_level="MINIMAL"),
                automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            )
            ex = ThreadPoolExecutor(max_workers=1)
            try:
                resp = ex.submit(
                    gemini.models.generate_content,
                    model=GEMINI_QA_MODEL,
                    contents=user_prompt,
                    config=cfg,
                ).result(timeout=10.0)
            finally:
                ex.shutdown(wait=False)
            if resp and resp.text and resp.text.strip():
                return resp.text.strip()
        except Exception as e:
            logger.warning(f"[MOM] Gemini MOM error, trying Groq: {e}")

    groq_ans = _query_groq(user_prompt, system_prompt=sys_prompt)
    return groq_ans.strip() if groq_ans else ""


def generate_meeting_mom(transcript_lines: List[str], participants: Optional[List[str]] = None) -> str:
    """Generates concise Minutes of Meeting (Summary, Key Decisions, Action Items) covering 100% of the transcript."""
    useful = [l for l in (transcript_lines or []) if l and _useful_transcript_line(l.split(": ", 1)[-1])]
    if len(useful) < 3:
        return ""
    p_line = f"Participants: {', '.join(sorted(set(participants)))}\n" if participants else ""
    mom_sys = (
        "You are a concise meeting secretary. Produce clear English Minutes of Meeting strictly from the transcript. "
        "Cover every major topic discussed (start, middle, and end). Use exactly three short sections:\n"
        "Summary:\n- ...\nKey Decisions:\n- ...\nAction Items:\n- Owner: Task\n"
        "Write '- None recorded' if a section has nothing explicit. Do not invent facts."
    )

    if len(useful) <= 300:
        mom_prompt = f"{p_line}Transcript:\n" + "\n".join(useful) + "\n\nMinutes of Meeting:"
        return _call_mom_llm(mom_sys, mom_prompt, max_tokens=650)

    # Map-Reduce for long (>300 lines) meetings so 0% of middle topics are dropped without hitting token limits
    from concurrent.futures import ThreadPoolExecutor
    chunks = [useful[i:i + 200] for i in range(0, len(useful), 200)]
    map_sys = (
        "Extract all key discussion topics, decisions, and action items (with speaker names) "
        "from this meeting segment as concise bullet points. Do not invent facts."
    )

    def _summarize_chunk(idx_chunk):
        idx, ch = idx_chunk
        prompt = f"{p_line}Segment {idx + 1}/{len(chunks)}:\n" + "\n".join(ch) + "\n\nSegment Notes:"
        return _call_mom_llm(map_sys, prompt, max_tokens=400)

    with ThreadPoolExecutor(max_workers=min(4, len(chunks))) as ex:
        part_notes = [res for res in ex.map(_summarize_chunk, enumerate(chunks)) if res]

    if not part_notes:
        fallback_sample = useful[:30] + ["..."] + useful[-120:]
        return _call_mom_llm(mom_sys, f"{p_line}Transcript:\n" + "\n".join(fallback_sample) + "\n\nMinutes of Meeting:", max_tokens=650)

    merge_prompt = f"{p_line}Combined Meeting Segment Notes:\n" + "\n\n".join(part_notes) + "\n\nMinutes of Meeting:"
    return _call_mom_llm(mom_sys, merge_prompt, max_tokens=700)
