"""Turns a spoken line into a task proposal for a coding agent, or one sentence that says why nothing started.

A line is a task only when it starts with "new task", "task for" or "dispatch", or with an agent's name and a mode verb
in its first four words ("Codex, investigate ..."). A small model then reads the fields as strict JSON, and code checks
every field, so the model can narrow a request but never widen it:

    agent   the agent named at the start, else one the model picked that was heard, else Claude Code.
            Devin, which spends ACUs, never without its name.
    repo    one from targets.json that was heard, else the default. A repo named but not on the list is refused.
    mode    investigate unless a mode word says otherwise. Fix only with fix, patch or repair in the transcript.
    task    copied word for word from the transcript, at least four words.

Without a model, or when it fails, fixed rules read the same fields and the same checks apply.

From the beaver's New task screen the agent is already chosen (parse_task's `agent`): the whole line is the task, no
starter needed ("Devin, ..." is still fine), and the agent is that one; the repo, the mode and the refusals as above.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass

from targets import Target

log = logging.getLogger("beaver.tasks")

MODEL = "gpt-4.1-mini"
MIN_TASK_WORDS = 4
TITLE_WORDS = 8
SPOKEN_TASK_WORDS = 20
DEVIN_ACUS = 2  # the most one voice task may spend; the readback says it
NOTHING = "Nothing started."
HOLD_TO_START = " Hold to start."  # the readback's end; the beaver's card leaves it out (its button says Start)
AGENTS = {"claude": "Claude", "codex": "Codex", "devin": "Devin", "antigravity": "Antigravity"}  # id -> the name the beaver says
MODES = ("investigate", "report", "fix")

_STARTER = re.compile(r"^\W*(?:new\s+task|task\s+for|dispatch)\b", re.I)
_WORD = re.compile(r"[\w'’]+")
_SEPARATOR = re.compile(r"[,:;.!?–—]|\s-\s")  # a pause in the transcript
_FIX = re.compile(r"\b(?:fix|patch|repair)\b", re.I)
_AND_FIX = re.compile(r"\b(?:investigate|look\s+into|check|find\s+out)\s+and\s+(?:fix|patch|repair)\b", re.I)


def _phrases(pairs) -> list[tuple[tuple[str, ...], object]]:
    """(words, value) pairs, longest first, so "claude code" wins over "claude"."""
    return sorted(((tuple(p.split()), v) for p, v in pairs), key=lambda pair: -len(pair[0]))


# "Cloud" is how speech to text often hears "Claude".
_AGENT_WORDS = _phrases([("claude code", "claude"), ("claude", "claude"), ("cloud code", "claude"),
                         ("cloud", "claude"), ("codex", "codex"), ("devin", "devin"),
                         ("antigravity", "antigravity"), ("anti gravity", "antigravity"), ("agy", "antigravity")])
_VERBS = _phrases([("investigate", "investigate"), ("look into", "investigate"), ("check", "investigate"),
                   ("find out", "investigate"), ("why", "investigate"), ("report", "report"), ("write up", "report"),
                   ("summarize", "report"), ("audit", "report"), ("fix", "fix"), ("patch", "fix"), ("repair", "fix")])
# "Claude, why did you ..." is an answer to Claude, not a task, so "why" never starts one.
_START_VERBS = [(words, mode) for words, mode in _VERBS if words != ("why",)]
_FILLERS = _phrases([(f, None) for f in ("please", "can you", "could you", "would you", "to", "go", "for", "and")])
_PREPOSITIONS = {"in", "on", "for", "at"}
_REPO_WORDS = {"repo", "repository", "codebase"}
_NOT_NAMES = {"the", "a", "an", "this", "that", "these", "those", "my", "our", "your", "its", "their", "same", "other",
              "which", "what", "any", "each", "every", "it", "them"}
_VERB_CUES = {"please", "and", "to", "then", "you", "just"}  # "please fix" is a verb, "the fix" is not
# Everyday words of other languages (German, Spanish, French, Italian) that an English task does not use.
_FOREIGN = frozenset(
    "der das und nicht ist ich mich hier von mit warum wie auf ein eine el los las del que por para una esto pero "
    "les des une pour avec dans che".split())
_ACCENTED = re.compile(r"[^\x00-\x7f]")  # a letter outside ASCII: é, ü, ñ, ß and the like


@dataclass
class Proposal:
    agent: str  # "claude" | "codex" | "devin"
    mode: str  # "investigate" | "report" | "fix"
    target: Target
    task: str  # the words sent to the agent, verbatim from the transcript
    title: str  # at most 8 words, for the screen
    transcript: str


@dataclass
class Refusal:
    say: str  # one sentence, always ending "Nothing started."


@dataclass(frozen=True)
class _Word:
    text: str  # lower case
    start: int
    end: int


@dataclass(frozen=True)
class _Hit:
    """A known repo heard in the transcript."""
    target: Target
    start: int  # word index
    end: int
    after_preposition: bool  # "in backend", "on the crawler"


def _tokens(text: str) -> list[_Word]:
    return [_Word(m.group().lower().replace("’", "'"), m.start(), m.end()) for m in _WORD.finditer(text)]


def _at(words: list[_Word], i: int, phrases) -> tuple[object, int] | None:
    """(value, length in words) of the first phrase found at words[i], or None."""
    for phrase, value in phrases:
        if tuple(w.text for w in words[i:i + len(phrase)]) == phrase:
            return value, len(phrase)
    return None


def _pause(text: str, start: int, end: int) -> bool:
    return bool(_SEPARATOR.search(text[start:end]))


def is_task_start(text: str) -> bool:
    """True for "new task", "task for" or "dispatch" first, or an agent's name first with a mode verb in the first
    four words. Every other line keeps its usual path (brief, answer, repeat, focus)."""
    if _STARTER.match(text):
        return True
    words = _tokens(text)
    return bool(_at(words, 0, _AGENT_WORDS)) and any(_at(words, k, _START_VERBS) for k in range(min(4, len(words))))


def _repo_phrases(targets: list[Target]):
    return _phrases([(" ".join(w.text for w in _tokens(name)), t) for t in targets for name in (t.alias, *t.spoken)])


def _repo_hits(words: list[_Word], phrases) -> list[_Hit]:
    hits, i = [], 0
    while i < len(words):
        found = _at(words, i, phrases)
        if not found:
            i += 1
            continue
        before = i - 2 if i >= 1 and words[i - 1].text == "the" else i - 1
        hits.append(_Hit(found[0], i, i + found[1], before >= 0 and words[before].text in _PREPOSITIONS))
        i += found[1]
    return hits


def _unknown_named(words: list[_Word], hits: list[_Hit]) -> bool:
    """A name before a repo word that is not on the list: "the frontend repo"."""
    known = {k for h in hits for k in range(h.start, h.end)}
    return any(w.text in _REPO_WORDS and i > 0 and not {i, i - 1} & known and words[i - 1].text not in _NOT_NAMES
               for i, w in enumerate(words))


def _slot(text: str, words: list[_Word], i: int, phrases) -> tuple[Target, int] | None:
    """A known repo said in the head of the line: "in backend", "on the crawler", or "webapp" followed by a pause."""
    preposition = i < len(words) and words[i].text in _PREPOSITIONS
    j = i + preposition
    found = _at(words, j, phrases)
    if not found and j < len(words) and words[j].text == "the":
        j += 1
        found = _at(words, j, phrases)
    if not found:
        return None
    k = j + found[1]
    if k < len(words) and words[k].text in _REPO_WORDS:
        k += 1
    if preposition or k == len(words) or _pause(text, words[k - 1].end, words[k].start):
        return found[0], k - i
    return None


def _read_head(text: str, words: list[_Word], first: int, phrases):
    """The agent, mode and repo said before the task, and the word where the task starts.

    A mode verb said straight into its object ("fix the flaky test") stays in the task; one followed by a repo or a
    pause ("investigate webapp, why ...") does not."""
    agent = mode = repo = run = None  # run: the first word of the current run of mode verbs
    i = first
    while i < len(words):
        if found := _at(words, i, _AGENT_WORDS):
            agent, run = agent or found[0], None
        elif found := _slot(text, words, i, phrases):
            repo, run = repo or found[0], None
        elif found := _at(words, i, _VERBS):
            mode = mode or found[0]
            if run is None or _pause(text, words[i - 1].end, words[i].start):
                run = i
        elif not (found := _at(words, i, _FILLERS)):
            break
        i += found[1]
    end = words[i].start if i < len(words) else len(text)
    if run is not None and not _pause(text, words[run].start, end):
        i = run
    return agent, mode, repo, i


def _body_mode(text: str, words: list[_Word], i: int) -> str | None:
    """The first mode word used as a verb in the task: after a pause or after "please", "and", "to" and the like."""
    for k in range(i, len(words)):
        found = _at(words, k, _VERBS)
        if found and k > i and (words[k - 1].text in _VERB_CUES or _pause(text, words[k - 1].end, words[k].start)):
            return found[0]
    return None


def _is_foreign(words: list[_Word]) -> bool:
    marked = sum(w.text in _FOREIGN or bool(_ACCENTED.search(w.text)) for w in words)
    return marked >= 2 and marked * 4 >= len(words)


def _and_list(names: list[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _field(answer: dict | None, key: str) -> str:
    value = answer.get(key) if answer else None
    return value.strip() if isinstance(value, str) else ""


def _verbatim(task: str, transcript: str) -> str:
    """The task as the transcript has it, or "" when the model did not copy it word for word."""
    found = re.search(re.escape(task), transcript, re.I) if task else None
    return found.group() if found else ""


def _contains(words: list[_Word], name: str) -> bool:
    said = tuple(w.text for w in _tokens(name))
    return bool(said) and any(tuple(w.text for w in words[k:k + len(said)]) == said for k in range(len(words)))


def _lookup(name: str, phrases) -> Target | None:
    said = [w.text for w in _tokens(name)]
    while said and said[-1] in _REPO_WORDS:
        said.pop()
    by_words = dict(phrases)
    return by_words.get(tuple(said)) or (by_words.get(tuple(said[1:])) if said[:1] == ["the"] else None)


def _choose_repo(named: str, slot: Target | None, words, hits, phrases, targets, default_alias) -> Target | Refusal:
    """The target, or a refusal. Once a repo name was heard, the default never stands in for it."""
    unknown = Refusal(f"I only know {_and_list([t.alias for t in targets])}. {NOTHING}")
    heard = {h.target.alias for h in hits}
    if named:
        target = _lookup(named, phrases)
        if target and target.alias in heard:
            return target
        if not target and _contains(words, named):
            return unknown
    if slot:
        return slot
    if _unknown_named(words, hits):
        return unknown
    picks = {h.target.alias: h.target for h in hits if h.after_preposition} or {h.target.alias: h.target for h in hits}
    if len(picks) > 1:
        return Refusal(f"I'm not sure which repo. {NOTHING}")
    if picks:
        return next(iter(picks.values()))
    default = next((t for t in targets if t.alias == default_alias), None)
    return default or Refusal(f"Say which repo. {NOTHING}")


_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["agent", "mode", "repo", "task", "title", "unclear"],
    "properties": {
        "agent": {"type": "string", "enum": ["claude", "codex", "devin", "antigravity", ""]},
        "mode": {"type": "string", "enum": ["investigate", "report", "fix", ""]},
        "repo": {"type": "string"}, "task": {"type": "string"}, "title": {"type": "string"},
        "unclear": {"type": "boolean"},
    },
}


def _prompt(targets: list[Target]) -> str:
    known = "; ".join(f"{t.alias} (also heard as {', '.join(t.spoken)})" for t in targets)
    return (
        "A developer gives a coding agent a task by voice. Read it into JSON. "
        "agent: 'claude' (also heard as Claude Code or Cloud), 'codex', 'devin', or 'antigravity' (also heard as agy) when they name one, else ''. "
        "mode: 'investigate' (investigate, look into, check, find out, why), 'report' (report, write up, summarize, "
        "audit), 'fix' only when they say fix, patch or repair, else ''. "
        f"repo: the repo they name, as they said it, else ''. Known repos: {known}. "
        "task: what the agent should do, copied word for word from what they said, without the starter and the "
        "agent, mode and repo words. title: at most 8 words for a small screen. "
        "unclear: true only when it is not English or you cannot tell what the agent should do."
    )


async def _ask(client, model: str, text: str, targets: list[Target]) -> dict | None:
    """The model's reading of the line, or None when the call or its JSON fails."""
    try:
        r = await client.chat.completions.create(
            model=model, temperature=0, max_tokens=300,
            response_format={"type": "json_schema", "json_schema": {"name": "task", "strict": True, "schema": _SCHEMA}},
            messages=[{"role": "system", "content": _prompt(targets)},
                      {"role": "user", "content": f"They said: {text!r}"}],
        )
        answer = json.loads(r.choices[0].message.content)
    except Exception as exc:
        log.warning("Task parsing failed (%s): the fixed rules read the line", type(exc).__name__)
        return None
    return answer if isinstance(answer, dict) else None


async def parse_task(text: str, targets: list[Target], default_alias: str, *, client=None,
                     model: str = MODEL, agent: str | None = None) -> Proposal | Refusal:
    """A proposal for the hold card, or one sentence saying why nothing started. `agent`: chosen on the beaver before
    speaking ("claude", "codex" or "devin"), so the line needs no starter and that agent does the task."""
    if agent is not None and agent not in AGENTS:
        raise ValueError(f"unknown agent {agent!r}")
    text = " ".join((text or "").split())
    if not text:
        return Refusal(f"I did not hear a task. {NOTHING}")
    if agent is None and not is_task_start(text):
        return Refusal(f"Start with new task. {NOTHING}")
    starter = _STARTER.match(text)
    words = _tokens(text)
    first = sum(w.start < (starter.end() if starter else 0) for w in words)
    if _is_foreign(words[first:]):
        return Refusal(f"I only take tasks in English. {NOTHING}")
    short = Refusal(f"The task needs at least four words. {NOTHING}")
    if len(words) - first < MIN_TASK_WORDS:
        return short

    phrases = _repo_phrases(targets)
    head_agent, head_mode, slot, task_at = _read_head(text, words, first, phrases)
    answer = await _ask(client, model, text, targets) if client is not None else None
    if answer and answer.get("unclear") is True:
        return Refusal(f"I'm not sure what you want. {NOTHING}")

    target = _choose_repo(_field(answer, "repo"), slot, words, _repo_hits(words, phrases), phrases, targets,
                          default_alias)
    if isinstance(target, Refusal):
        return target

    heard_agents = {found[0] for k in range(first, len(words)) if (found := _at(words, k, _AGENT_WORDS))}
    said_agent = _field(answer, "agent")
    if agent is None:  # one chosen on the beaver stays: an agent named in the words never changes it
        if head_agent:
            agent = head_agent
        elif said_agent == "claude" or (said_agent in AGENTS and said_agent in heard_agents):
            agent = said_agent
        else:
            agent = "claude"

    rules_mode = head_mode or _body_mode(text, words, task_at) or "investigate"
    said_mode = _field(answer, "mode")
    mode = said_mode if said_mode in MODES and (said_mode != "fix" or _FIX.search(text)) else rules_mode
    if _AND_FIX.search(text):
        mode = "fix"

    task = _verbatim(_field(answer, "task"), text)
    if len(_tokens(task)) < MIN_TASK_WORDS:
        task = text[words[task_at].start:] if task_at < len(words) else ""
    if len(_tokens(task)) < MIN_TASK_WORDS:
        return short
    if mode == "fix" and not target.fix_allowed:
        return Refusal(f"{target.alias[:1].upper()}{target.alias[1:]} is read only from the beaver. {NOTHING}")
    if agent == "devin" and mode == "fix":
        return Refusal(f"Devin only investigates and reports from the beaver. {NOTHING}")

    title = " ".join((_field(answer, "title") or task).split()[:TITLE_WORDS]).strip(" .,;:!?")
    return Proposal(agent=agent, mode=mode, target=target, task=task, title=title, transcript=text)


def readback(p: Proposal) -> str:
    """What the beaver says before the hold: agent, repo, mode, the safety line, then the task cut to 20 words."""
    task = " ".join(p.task.split()[:SPOKEN_TASK_WORDS]).rstrip(" .,;:!?")
    if p.agent == "devin":
        return f"Devin in {p.target.alias}, up to {DEVIN_ACUS} ACUs, asked not to push: {task}. Hold to start."
    name = AGENTS[p.agent]
    if p.mode == "fix":
        return (f"{name} in {p.target.alias}. Fix, on a new branch from your last commit. "
                f"Your files stay as they are: {task}. Hold to start.")
    return f"{name} in {p.target.alias}. {p.mode.capitalize()}, read only: {task}. Hold to start."
