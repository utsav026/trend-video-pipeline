"""Hook + scene storyboard + platform copy generation (Stage 3)."""

from __future__ import annotations

import logging
import re

from trend_pipeline.config import NicheConfig
from trend_pipeline.generation.llm_client import LLMClient, LLMError, generate_structured
from trend_pipeline.models import ScoredTopic, TrendCandidate, VideoScript

log = logging.getLogger(__name__)

WORDS_PER_SECOND = 2.6  # edge-tts at +5% rate
MIN_WORDS, MAX_WORDS = 75, 120  # ~30-45 s of narration

SYSTEM_PROMPT = """You are an expert short-form video scriptwriter and fact-careful explainer.
You write 30-45 second vertical videos for YouTube Shorts and Instagram Reels.

Structure:
- Hook (0-3 s): one bold pattern-interrupt sentence that stops the scroll.
- Core insight (3-35 s): non-obvious context, mechanics, second-order effects or a contrarian
  read. SYNTHESISE - explain why it matters and how it works. Never recite or paraphrase the
  headline or a news article; the video must be original commentary.
- Takeaway / CTA (35-45 s): a concluding insight plus a question that invites comments.

Hard rules:
- Never invent statistics, quotes, dates or numbers. Only use figures present in the source
  material; otherwise speak qualitatively.
- No medical, legal or financial advice (no "buy/sell", dosages, legal recommendations).
- Conversational and spoken. Short sentences. No emojis or hashtags in narration.
- Spell numbers the way they should be spoken only if ambiguous; otherwise digits are fine."""

LANGUAGE_RULES = {
    "en": """Language: English.
- narration, overlay_text, titles, description and caption in natural spoken English.
- Leave tts_text empty.""",
    "hinglish": """Language: Hinglish - the Hindi-English mix Indian tech creators speak
(e.g. "Aaj ki sabse badi tech news yeh hai ki Waymo ki self-driving cars ab har city mein
aa rahi hain"). Hindi grammar and everyday Hindi words; keep technical terms, product and
company names in English.
- narration: Hinglish in ROMAN script (it becomes the on-screen captions).
- tts_text (REQUIRED for every scene): exactly the same words in the same order as
  narration, but write the Hindi words in Devanagari and keep the English words in Latin
  script, e.g. "आज की सबसे बड़ी tech news यह है कि Waymo की self-driving cars अब हर city में
  आ रही हैं". It MUST have the same number of words as narration.
- EVERY spoken sentence is Hinglish, including the hook and the closing call to action.
  The suggested hook and call to action above are English: TRANSLATE them into Hinglish,
  never copy them in English. hook = the Hinglish hook sentence that opens scenes[0].
- overlay_text, youtube_title, youtube_description and instagram_caption: Hinglish in
  Roman script (e.g. title "Waymo ne 4,500 robotaxis kyun wapas bulaye? #Shorts").
  Only youtube_tags and search_query stay in English.""",
}


def build_prompt(topic: ScoredTopic, candidate: TrendCandidate | None, niche: NicheConfig) -> str:
    source = ""
    if candidate:
        source = (
            f"Source: {candidate.source} ({candidate.url})\n"
            f"Source summary: {candidate.summary[:1200] or '(none)'}\n"
        )
    return f"""Write the script for this trending topic.

Topic: {topic.title}
{source}Suggested angle: {topic.angle}
Suggested hook: {topic.target_hook}
Niche: {niche.name} - {niche.description.strip()}
Channel: {niche.brand.name}
Closing call to action to adapt: {niche.cta}

{LANGUAGE_RULES.get(niche.language, LANGUAGE_RULES["en"])}

Requirements:
- topic_id: "{topic.candidate_id}"
- 4 to 6 scenes, indexed from 0. Total narration {MIN_WORDS}-{MAX_WORDS} words.
- scenes[0].narration MUST begin with the hook sentence, word for word.
- The last scene carries the takeaway and the comment-bait question.
- Each scene: visual_type "broll" (real footage) or "graphic_card" (a stat or key phrase on a
  designed card). Use at least one of each. search_query: 2-4 concrete, filmable English words
  for stock footage (e.g. "server room lights", not abstract concepts). overlay_text: max 6
  words; for graphic_card it is the big callout (a number or short phrase).
- estimated_duration_sec per scene = its words / {WORDS_PER_SECOND}.
- full_narration: all scene narrations joined with spaces.
- youtube_title: max 70 characters INCLUDING " #Shorts" at the end.
- youtube_description: 2-4 sentences of context, then 3-5 hashtags.
- youtube_tags: 5-15 short tags.
- instagram_caption: 1-3 sentences plus exactly 5-8 niche hashtags at the end."""


_HASHTAG = re.compile(r"#\w+")


def _hashtagify(word: str) -> str:
    return "#" + re.sub(r"[^\w]", "", word.title().replace(" ", ""))


def postprocess(data: dict, topic: ScoredTopic, niche: NicheConfig) -> dict:
    """Make the LLM output satisfy invariants it commonly gets slightly wrong."""
    data["topic_id"] = topic.candidate_id
    scenes = data.get("scenes") or []
    for i, s in enumerate(scenes):
        s["index"] = i
        words = len(str(s.get("narration", "")).split())
        s["estimated_duration_sec"] = round(min(20.0, max(1.0, words / WORDS_PER_SECOND)), 1)
    if niche.language == "en":
        for s in scenes:
            s["tts_text"] = ""
    hook = str(data.get("hook", "")).strip()
    first = str(scenes[0].get("narration", "")).strip() if scenes else ""
    if scenes and hook and not first.startswith(hook[:30]):
        if scenes[0].get("tts_text"):
            # Prepending would desync the TTS text; make the hook the spoken opener instead.
            m = re.match(r".+?[.!?](?=\s|$)", first)
            opener = m.group(0) if m and len(m.group(0)) >= 10 else first
            data["hook"] = opener[:150]
        else:
            scenes[0]["narration"] = f"{hook} {first}".strip()
    data["full_narration"] = " ".join(str(s.get("narration", "")).strip() for s in scenes)

    title = str(data.get("youtube_title", ""))
    title = re.sub(r"\s*#shorts\b", "", title, flags=re.IGNORECASE).strip()
    data["youtube_title"] = f"{title[:61].rstrip()} #Shorts"

    data["youtube_tags"] = [str(t).lstrip("#")[:30] for t in data.get("youtube_tags", [])][:15]
    data["youtube_description"] = str(data.get("youtube_description", ""))[:5000]

    caption = str(data.get("instagram_caption", "")).strip()
    tags = _HASHTAG.findall(caption)
    if len(tags) > 8:
        body = re.sub(r"\s+", " ", _HASHTAG.sub("", caption)).strip()
        caption = f"{body}\n\n{' '.join(list(dict.fromkeys(tags))[:8])}"
    elif len(tags) < 5:
        extra = [_hashtagify(k) for k in (*data["youtube_tags"], *niche.keywords)]
        for t in extra:
            if len(tags) >= 5:
                break
            if len(t) > 2 and t.lower() not in {x.lower() for x in tags}:
                tags.append(t)
                caption += f" {t}"
    data["instagram_caption"] = caption[:2200]
    return data


def validate_length(script: VideoScript) -> None:
    words = len(script.full_narration.split())
    if not (MIN_WORDS * 0.85 <= words <= MAX_WORDS * 1.15):
        raise LLMError(f"Narration is {words} words; expected {MIN_WORDS}-{MAX_WORDS}.")
    if {s.visual_type for s in script.scenes} != {"broll", "graphic_card"}:
        log.warning("Script uses only one visual type: %s", script.scenes[0].visual_type)


def write_script(
    llm: LLMClient,
    topic: ScoredTopic,
    candidate: TrendCandidate | None,
    niche: NicheConfig,
    attempts: int = 2,
) -> VideoScript:
    prompt = build_prompt(topic, candidate, niche)
    last: Exception | None = None
    for _ in range(attempts):
        try:
            script = generate_structured(
                llm,
                SYSTEM_PROMPT,
                prompt,
                VideoScript,
                preprocess=lambda d: postprocess(d, topic, niche),
            )
            validate_length(script)
            return script
        except LLMError as exc:
            last = exc
            log.warning("Script attempt rejected: %s", exc)
            prompt += f"\n\nPrevious attempt was rejected: {exc}. Fix it."
    raise LLMError(f"Could not generate a valid script: {last}")
