#!/usr/bin/env python3
"""
eval_ablation.py - Ablation evaluation for AdNova (sichenz/AdNova).

Compares, on the same campaign briefs and the same ad format:

  baseline : one plain GPT-4 (DEFAULT_MODEL) prompt built from the brief.
             No audience analysis, planning, brand voice, FAISS memory or reflection.
  adnova   : the real AdNova agent, run the way the CLI/web UI intends:
               Round 1  MarketingAdAgent.create_campaign_brief()  (audience analysis + FAISS memory)
                        MarketingAdAgent.generate_ad()            (planning + brand voice + ad generator)
                        -> a simulated client critiques Round 1 (fixed feedback from eval_briefs.json,
                           or --feedback-mode llm for a persona-driven simulated client)
                        MarketingAdAgent.process_feedback()       (feedback processing, FAISS memory,
                                                                   reflection -> data/insights/<brief>_strategy.json)
               Round 2  regeneration with the feedback record, the reflection strategy and
                        FAISS-retrieved memories (see NOTE below).

With --rounds 2 (default) both conditions get two drafts and one round of client feedback.
The baseline's second draft is a plain "revise this using the feedback" prompt with no memory
or reflection. Use --rounds 1 to compare first drafts only (no feedback involved).

NOTE on regeneration: ui/cli.py and ui/web_app.py call MarketingAdAgent.regenerate_ad(...),
but core/agent.py in the public repo does not define regenerate_ad (get_ad_recommendations is
missing too). If your local copy defines regenerate_ad, this script calls it. Otherwise it
reproduces that step with AdGenerator.regenerate() (tools/ad_generator.py), passing the
reflection strategy (FeedbackProcessor.get_client_strategy) and FAISS memories
(AgentMemory.search) through regenerate()'s existing "changes" argument. The
"regeneration_path" field in eval_results.json records which path ran.

Scoring is blind: an LLM judge sees the brief and two anonymised outputs "A" and "B" in a
seeded random order, scores each on a 1-5 rubric and picks A / B / Tie. With --double-judge
(default) every pair is judged again with A and B swapped to control for position bias.

All AdNova file writes (data/...) happen in a throwaway sandbox folder, so your real data/
folder and FAISS index are never touched.

Usage (from the AdNova repo root):
  python eval_ablation.py --dry-run
  python eval_ablation.py --judge anthropic
  python eval_ablation.py --judge openai --judge-model gpt-4o
"""
import argparse
import csv
import hashlib
import json
import math
import os
import random
import re
import shutil
import sys
import tempfile
import time
import traceback
import uuid
from datetime import datetime

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

CRITERIA = {
    "brand_audience_alignment": "Brand & Audience Alignment: fits the brief's tone, brand and target audience.",
    "strategic_specificity": "Strategic Specificity: concrete, brief-specific strategy, benefits and details rather than generic copy.",
    "clarity_persuasion": "Clarity & Persuasion: clear, well-written, compelling and appropriate for the platform.",
    "cta_actionability": "Actionability / CTA Strength: clear, motivating next step that supports the campaign goals.",
    "feedback_responsiveness": "Feedback Responsiveness: addresses the client's feedback on the earlier draft (Round 2 only).",
}
BRIEF_FIELDS = ["product_name", "description", "target_audience", "campaign_goals", "tone",
                "key_selling_points", "campaign_duration", "budget", "platform", "competitors",
                "additional_notes"]
TONE_OPTIONS = ["professional", "casual", "humorous", "inspirational",
                "urgent", "educational", "friendly", "luxurious"]


# --------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------
def log(msg):
    print(msg, flush=True)


def stable_int(*parts):
    h = hashlib.sha256("|".join(str(p) for p in parts).encode("utf-8")).hexdigest()
    return int(h[:12], 16)


def format_brief(brief, ad_type):
    lines = [
        f"Ad format: {ad_type.replace('_', ' ')}",
        f"Product/Service: {brief.get('product_name', '')}",
        f"Description: {brief.get('description', '')}",
        f"Target Audience: {brief.get('target_audience', '')}",
        f"Campaign Goals: {brief.get('campaign_goals', '')}",
        f"Tone: {brief.get('tone') or 'professional'}",
        f"Key Selling Points: {', '.join(brief.get('key_selling_points') or []) or 'Not specified'}",
        f"Platform: {brief.get('platform') or 'Not specified'}",
    ]
    if brief.get("competitors"):
        lines.append(f"Competitors: {', '.join(brief['competitors'])}")
    if brief.get("additional_notes"):
        lines.append(f"Additional Notes: {brief['additional_notes']}")
    return "\n".join(lines)


def format_variations(variations):
    return "\n\n".join(f"Variation {i + 1}:\n{str(v).strip()}" for i, v in enumerate(variations))


def parse_numbered(content, expected):
    """Split '1. ...' / 'Variation 1:' output into a list; fall back to the whole text."""
    if not content:
        return [""]
    pattern = re.compile(r"^\s*(?:\*\*)?\s*(?:Variation\s+)?(\d+)\s*[\.\):\-]\s*(?:\*\*)?\s*", re.I)
    chunks, current = [], None
    for line in content.splitlines():
        m = pattern.match(line)
        if m and int(m.group(1)) == len(chunks) + (2 if current is not None else 1):
            if current is not None:
                chunks.append(current.strip())
            current = line[m.end():]
        elif current is not None:
            current += "\n" + line
    if current is not None:
        chunks.append(current.strip())
    chunks = [c for c in chunks if c]
    if not chunks:
        return [content.strip()]
    return chunks


def extract_json(text):
    if text is None:
        raise ValueError("empty model response")
    t = text.strip()
    fence = chr(96) * 3
    if fence in t:
        m = re.search(re.escape(fence) + r"(?:json)?\s*(.*?)" + re.escape(fence), t, re.S)
        if m:
            t = m.group(1).strip()
    start, end = t.find("{"), t.rfind("}")
    if start == -1 or end == -1:
        raise ValueError(f"no JSON object in response: {text[:200]}")
    return json.loads(t[start:end + 1])


def load_briefs(path):
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, dict):
        data = data.get("briefs", [data])
    items = []
    for i, entry in enumerate(data):
        if "brief" in entry:  # eval_briefs.json format
            brief = dict(entry["brief"])
            item = {"eval_id": entry.get("eval_id", f"b{i + 1:02d}"),
                    "ad_type": entry.get("ad_type", "social_media_post"),
                    "simulated_feedback": entry.get("simulated_feedback"),
                    "client_persona": entry.get("client_persona", "")}
        else:  # a raw AdNova brief, e.g. from data/campaign_briefs/
            brief = dict(entry)
            item = {"eval_id": f"b{i + 1:02d}", "ad_type": "social_media_post",
                    "simulated_feedback": None, "client_persona": ""}
        brief = {k: brief.get(k) for k in BRIEF_FIELDS}
        brief["key_selling_points"] = brief.get("key_selling_points") or []
        brief["competitors"] = brief.get("competitors") or []
        brief["tone"] = brief.get("tone") or "professional"
        item["brief"] = brief
        items.append(item)
    return items


def validate_briefs(items):
    problems = []
    for it in items:
        b = it["brief"]
        for field in ["product_name", "description", "target_audience", "campaign_goals"]:
            if not b.get(field):
                problems.append(f"{it['eval_id']}: missing {field}")
        if b.get("tone") and b["tone"] not in TONE_OPTIONS:
            problems.append(f"{it['eval_id']}: tone '{b['tone']}' not in AdNova TONE_OPTIONS")
        if not it.get("simulated_feedback"):
            problems.append(f"{it['eval_id']}: no simulated_feedback (a simulated client will write feedback)")
    return problems


# --------------------------------------------------------------------------------------
# Model clients
# --------------------------------------------------------------------------------------
class OpenAIChat:
    def __init__(self, model):
        from openai import OpenAI
        self.client = OpenAI()
        self.model = model

    def complete(self, system, user, temperature=0.7, max_tokens=1000):
        r = self.client.chat.completions.create(
            model=self.model,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            temperature=temperature, max_tokens=max_tokens)
        return r.choices[0].message.content


class AnthropicChat:
    def __init__(self, model):
        import anthropic
        self.client = anthropic.Anthropic()
        self.model = model

    def complete(self, system, user, temperature=0.0, max_tokens=1500):
        r = self.client.messages.create(model=self.model, max_tokens=max_tokens,
                                        temperature=temperature, system=system,
                                        messages=[{"role": "user", "content": user}])
        return "".join(getattr(b, "text", "") for b in r.content)


class MockChat:
    """Deterministic stand-in used by --dry-run. Makes no network calls."""
    def __init__(self, model="mock"):
        self.model = model

    def complete(self, system, user, temperature=0.7, max_tokens=1000):
        n = stable_int(system, user)
        if "SCORING TASK" in system:
            def scores(seed):
                return {c: 1 + (stable_int(seed, c) % 5) for c in CRITERIA}
            winner = ["A", "B", "Tie"][n % 3]
            return json.dumps({"A": scores(n), "B": scores(n + 1), "winner": winner, "reason": "mock"})
        if "SIMULATED CLIENT" in system:
            return json.dumps({"feedback": "Mock client feedback: be more specific.", "score": 6})
        return "\n".join(f"{i}. Mock {self.model} variation {i} ({n % 1000})" for i in range(1, 4))


# --------------------------------------------------------------------------------------
# Simulated client feedback
# --------------------------------------------------------------------------------------
def simulated_client_feedback(item, round1_text, mode, client):
    fixed = item.get("simulated_feedback")
    if mode == "fixed" and fixed and fixed.get("feedback"):
        return {"feedback": fixed["feedback"], "score": fixed.get("score"), "source": "fixed"}
    persona = item.get("client_persona") or "A marketing client who wants ads that fit the brief closely."
    system = ("SIMULATED CLIENT. You are a marketing client reviewing ad drafts. "
              "Reply with JSON only: {\"feedback\": \"...\", \"score\": 1-10}.")
    user = (f"Your persona: {persona}\n\nCampaign brief:\n{format_brief(item['brief'], item['ad_type'])}\n\n"
            f"Ad drafts:\n{round1_text}\n\nGive 2-4 sentences of specific, honest feedback.")
    raw = client.complete(system, user, temperature=0.3, max_tokens=300)
    try:
        d = extract_json(raw)
        return {"feedback": str(d.get("feedback", raw)), "score": d.get("score"), "source": "llm"}
    except Exception:
        return {"feedback": raw.strip(), "score": None, "source": "llm"}


# --------------------------------------------------------------------------------------
# Baseline condition (plain single-prompt GPT-4)
# --------------------------------------------------------------------------------------
BASELINE_SYSTEM = "You are an expert marketing copywriter who writes compelling ad content."


def baseline_round1_prompt(brief, ad_type, variations):
    return (f"Create {variations} compelling {ad_type.replace('_', ' ')} variations for this campaign brief.\n\n"
            f"{format_brief(brief, ad_type)}\n\n"
            "Each variation should grab attention, highlight a key benefit, include a clear call-to-action, "
            "match the tone, and resonate with the target audience.\n\nPresent each variation clearly numbered.")


def baseline_round2_prompt(brief, ad_type, round1_variations, feedback):
    score = f"\nScore: {feedback.get('score')}/10" if feedback.get("score") else ""
    return (f"Improve the following {ad_type.replace('_', ' ')} variations based on the client feedback.\n\n"
            f"ORIGINAL CONTENT:\n{format_variations(round1_variations)}\n\n"
            f"CAMPAIGN BRIEF:\n{format_brief(brief, ad_type)}\n\n"
            f"Client Feedback:\n{feedback['feedback']}{score}\n\n"
            f"Create {len(round1_variations)} improved variations that address the feedback while keeping what "
            "worked. Present each variation clearly numbered.")


def run_baseline(item, client, variations, rounds, feedback_fn):
    brief, ad_type = item["brief"], item["ad_type"]
    t0 = time.time()
    p1 = baseline_round1_prompt(brief, ad_type, variations)
    r1 = parse_numbered(client.complete(BASELINE_SYSTEM, p1, temperature=0.9, max_tokens=1000), variations)
    latency = time.time() - t0
    out = {"round1_variations": r1, "round1_latency_s": round(latency, 2), "prompts": {"round1": p1}}
    final, feedback = r1, None
    if rounds == 2:
        feedback = feedback_fn(item, format_variations(r1))
        t1 = time.time()
        p2 = baseline_round2_prompt(brief, ad_type, r1, feedback)
        final = parse_numbered(client.complete(BASELINE_SYSTEM, p2, temperature=0.9, max_tokens=1000), len(r1))
        latency += time.time() - t1
        out["prompts"]["round2"] = p2
    out.update({"final_variations": final, "feedback_given": feedback,
                "latency_s": round(latency, 2), "model": client.model})
    return out


# --------------------------------------------------------------------------------------
# AdNova condition (real repo code)
# --------------------------------------------------------------------------------------
class AdNovaRunner:
    def __init__(self, repo, sandbox_root, variations, rounds, use_strategy, use_faiss, skip_media, dry_run):
        self.repo, self.sandbox_root = repo, sandbox_root
        self.variations, self.rounds = variations, rounds
        self.use_strategy, self.use_faiss = use_strategy, use_faiss
        self.skip_media, self.dry_run = skip_media, dry_run
        self.agent = None
        self.model_label = "gpt-4"
        self._cwd = None

    def setup(self):
        if self.dry_run:
            return
        repo = os.path.abspath(self.repo)
        if not os.path.exists(os.path.join(repo, "core", "agent.py")):
            raise SystemExit(f"AdNova repo not found at {repo}. Run from the repo root or pass --repo /path/to/AdNova.")
        sys.path.insert(0, repo)
        os.makedirs(self.sandbox_root, exist_ok=True)
        self._cwd = os.getcwd()
        # Load the repo's .env (OPENAI_API_KEY) before leaving the repo folder.
        try:
            from dotenv import load_dotenv
            for cand in [os.path.join(repo, "config", ".env"), os.path.join(repo, ".env")]:
                if os.path.exists(cand):
                    load_dotenv(cand)
        except ImportError:
            pass
        os.chdir(self.sandbox_root)  # all AdNova data/ writes go to the sandbox
        try:
            import core.agent  # noqa: F401  (imports torch through tools/visual_generator.py)
        except SystemExit:
            raise SystemExit("AdNova could not start: OPENAI_API_KEY is missing. Put it in config/.env or export it.")
        from config.settings import DEFAULT_MODEL
        self.model_label = DEFAULT_MODEL

    def teardown(self):
        if self._cwd:
            os.chdir(self._cwd)

    def _fresh_agent(self, eval_id):
        """New sandbox + new agent per brief, so memory and strategy never leak across briefs."""
        box = os.path.join(self.sandbox_root, f"{eval_id}_{uuid.uuid4().hex[:6]}")
        os.makedirs(box, exist_ok=True)
        os.chdir(box)
        # settings.py creates data/ folders only once, at import time, so create them in each sandbox.
        for d in ["data/campaign_briefs", "data/generated_ads", "data/feedback", "data/insights",
                  "data/brand_voices", "data/visual_content"]:
            os.makedirs(d, exist_ok=True)
        from core.agent import MarketingAdAgent
        self.agent = MarketingAdAgent(debug_mode=False)
        return box

    def _faiss_context(self, brief, ad_record, k=4):
        query = f"{brief['product_name']} {brief['description']} {ad_record['ad_type']}"
        try:
            hits = self.agent.memory.search(query, k=k + 2)
        except Exception as e:  # retrieval problems should never kill a run
            return [], f"FAISS search failed: {e}"
        lines = []
        for h in hits:
            t = h.get("type")
            if t == "feedback":
                fb = self.agent.memory.get_feedback(h.get("feedback_id"))
                if fb:
                    lines.append(f"- Past client feedback: {fb.get('feedback')} (score {fb.get('score')})")
            elif t == "generated_ad":
                ad = self.agent.memory.get_generated_ad(h.get("ad_id"))
                if ad and ad.get("ad_id") != ad_record.get("ad_id") and ad.get("variations"):
                    lines.append(f"- Earlier {ad.get('ad_type')} draft: {str(ad['variations'][0])[:300]}")
            elif t == "campaign_brief":
                lines.append(f"- Campaign brief in memory: {h.get('product_name')}")
            if len(lines) >= k:
                break
        return lines, None

    def _strategy_context(self, brief_id):
        strat = self.agent.reflection.get_client_strategy(brief_id)
        if not strat:
            return []
        lines = []
        for key, label in [("key_insights", "Key insight"), ("strengths_to_maintain", "Strength to keep"),
                           ("areas_to_improve", "Area to improve"), ("client_preferences", "Client preference"),
                           ("effective_approaches", "Effective approach")]:
            for v in strat.get(key, []) or []:
                lines.append(f"- {label}: {v}")
        return lines

    def _regenerate(self, ad_record, brief, feedback_record):
        agent = self.agent
        if hasattr(agent, "regenerate_ad"):
            try:
                new = agent.regenerate_ad(ad_id=ad_record["ad_id"], feedback_id=feedback_record["feedback_id"])
                return list(new["variations"]), "MarketingAdAgent.regenerate_ad", [], []
            except (TypeError, AttributeError, KeyError):
                pass  # unexpected signature: fall back to the reproduction below
        changes, strat_lines, faiss_lines = {}, [], []
        if self.use_strategy:
            strat_lines = self._strategy_context(brief["brief_id"])
            if strat_lines:
                changes["reflection_strategy (learned from feedback)"] = "\n" + "\n".join(strat_lines)
        if self.use_faiss:
            faiss_lines, _ = self._faiss_context(brief, ad_record)
            if faiss_lines:
                changes["retrieved_memories (FAISS)"] = "\n" + "\n".join(faiss_lines)
        variations = agent.ad_generator.regenerate(original_ad=ad_record, campaign_brief=brief,
                                                   feedback=feedback_record, changes=changes or None)
        # Save like generate_ad does, and add to FAISS memory.
        new_record = {"ad_id": str(uuid.uuid4()), "brief_id": brief["brief_id"],
                      "created_at": datetime.now().isoformat(), "ad_type": ad_record["ad_type"],
                      "variations": variations, "brand_voice_used": ad_record.get("brand_voice_used", {}),
                      "regenerated_from": ad_record["ad_id"], "feedback_id": feedback_record["feedback_id"]}
        os.makedirs("data/generated_ads", exist_ok=True)
        with open(os.path.join("data/generated_ads", f"{new_record['ad_id']}.json"), "w") as f:
            json.dump(new_record, f, indent=2)
        try:
            agent.memory.add_generated_ad(new_record)
        except Exception:
            pass
        return list(variations), "AdGenerator.regenerate (+strategy/FAISS via changes)", strat_lines, faiss_lines

    def run(self, item, feedback_fn):
        if self.dry_run:
            return self._mock(item, feedback_fn)
        brief_in, ad_type = item["brief"], item["ad_type"]
        self._fresh_agent(item["eval_id"])
        agent = self.agent
        t0 = time.time()
        brief = agent.create_campaign_brief(
            product_name=brief_in["product_name"], description=brief_in["description"],
            target_audience=brief_in["target_audience"], campaign_goals=brief_in["campaign_goals"],
            tone=brief_in["tone"], key_selling_points=brief_in["key_selling_points"],
            campaign_duration=brief_in["campaign_duration"], budget=brief_in["budget"],
            platform=brief_in["platform"], competitors=brief_in["competitors"],
            additional_notes=brief_in["additional_notes"])
        ad = agent.generate_ad(campaign_brief=brief, ad_type=ad_type, variations=self.variations)
        media = None
        if not self.skip_media:
            media = agent.generate_visual_content(campaign_brief=brief, content_type="image", count=1)
        latency = time.time() - t0
        r1 = list(ad["variations"])
        out = {"brief_id": brief["brief_id"], "round1_ad_id": ad["ad_id"], "round1_variations": r1,
               "round1_latency_s": round(latency, 2), "media": media}
        final, feedback = r1, None
        if self.rounds == 2:
            feedback = feedback_fn(item, format_variations(r1))
            t1 = time.time()
            fb_record = agent.process_feedback(ad_id=ad["ad_id"], feedback=feedback["feedback"],
                                               score=feedback.get("score"))
            final, path, strat_lines, faiss_lines = self._regenerate(ad, brief, fb_record)
            latency += time.time() - t1
            out.update({"feedback_id": fb_record["feedback_id"], "regeneration_path": path,
                        "strategy_context": strat_lines, "faiss_context": faiss_lines,
                        "strategy_file_exists": os.path.exists(
                            os.path.join("data/insights", f"{brief['brief_id']}_strategy.json")),
                        "faiss_index_size": int(agent.memory.index.ntotal)})
        out.update({"final_variations": list(final), "feedback_given": feedback,
                    "latency_s": round(latency, 2), "model": self.model_label})
        return out

    def _mock(self, item, feedback_fn):
        n = stable_int("adnova", item["eval_id"])
        name = item["brief"]["product_name"]
        r1 = [f"Mock AdNova round-1 variation {i} for {name}" for i in range(1, self.variations + 1)]
        out = {"brief_id": f"mock-{item['eval_id']}", "round1_variations": r1, "round1_latency_s": 1.0 + n % 3}
        final, feedback, lat = r1, None, out["round1_latency_s"]
        if self.rounds == 2:
            feedback = feedback_fn(item, format_variations(r1))
            final = [f"Mock AdNova round-2 variation {i} ({n % 97})" for i in range(1, self.variations + 1)]
            lat += 2.0
            out.update({"regeneration_path": "mock", "strategy_context": ["- mock insight"],
                        "faiss_context": ["- mock memory"], "strategy_file_exists": True, "faiss_index_size": 4})
        out.update({"final_variations": final, "feedback_given": feedback, "latency_s": lat, "model": "mock-gpt-4"})
        return out


# --------------------------------------------------------------------------------------
# Blind LLM judge
# --------------------------------------------------------------------------------------
def judge_system(rounds):
    crit = [c for c in CRITERIA if rounds == 2 or c != "feedback_responsiveness"]
    rubric = "\n".join(f"- {c}: {CRITERIA[c]}" for c in crit)
    keys = ", ".join(f'"{c}": 1-5' for c in crit)
    system = ("SCORING TASK. You are an impartial senior marketing reviewer. You will see a campaign brief and two "
              "anonymous ad submissions, A and B. You do not know how either was produced. Judge only what is written.\n"
              "Score each submission on these criteria using integers from 1 (poor) to 5 (excellent):\n"
              f"{rubric}\n"
              "Then pick the better overall submission: \"A\", \"B\", or \"Tie\". Use Tie only if they are genuinely equal.\n"
              "Ignore length differences unless they hurt the ad. Return JSON only, in this form:\n"
              f'{{"A": {{{keys}}}, "B": {{{keys}}}, "winner": "A|B|Tie", "reason": "one sentence"}}')
    return system, crit


def judge_user(item, text_a, text_b, feedback, rounds):
    fb = ""
    if rounds == 2 and feedback:
        fb = f"\n\nClient feedback given on an earlier draft of this campaign:\n{feedback['feedback']}"
    return (f"CAMPAIGN BRIEF\n{format_brief(item['brief'], item['ad_type'])}{fb}\n\n"
            f"SUBMISSION A\n{text_a}\n\nSUBMISSION B\n{text_b}")


def normalize_judgment(raw, crit):
    d = extract_json(raw) if isinstance(raw, str) else raw
    res = {}
    for side in ("A", "B"):
        s = d.get(side) or {}
        res[side] = {}
        for c in crit:
            v = s.get(c)
            try:
                v = int(round(float(v)))
            except (TypeError, ValueError):
                raise ValueError(f"judge returned non-numeric score for {side}.{c}: {v!r}")
            res[side][c] = min(5, max(1, v))
    w = str(d.get("winner", "Tie")).strip().upper()
    res["winner"] = w if w in ("A", "B") else "Tie"
    res["reason"] = d.get("reason", "")
    return res


def blind_judge(item, outputs, judge, seed, rounds, double_judge):
    """outputs: {'baseline': text, 'adnova': text, 'feedback': ...}. Returns per-condition scores and winner."""
    system, crit = judge_system(rounds)
    rng = random.Random(stable_int(seed, item["eval_id"]))
    first_a = rng.choice(["baseline", "adnova"])
    orders = [first_a]
    if double_judge:
        orders.append("adnova" if first_a == "baseline" else "baseline")
    feedback = outputs.get("feedback")
    per_cond = {"baseline": {c: [] for c in crit}, "adnova": {c: [] for c in crit}}
    votes, calls = [], []
    for a_cond in orders:
        b_cond = "adnova" if a_cond == "baseline" else "baseline"
        raw = judge.complete(system, judge_user(item, outputs[a_cond], outputs[b_cond], feedback, rounds),
                             temperature=0.0, max_tokens=1200)
        j = normalize_judgment(raw, crit)
        for c in crit:
            per_cond[a_cond][c].append(j["A"][c])
            per_cond[b_cond][c].append(j["B"][c])
        votes.append("Tie" if j["winner"] == "Tie" else (a_cond if j["winner"] == "A" else b_cond))
        calls.append({"A_is": a_cond, "B_is": b_cond, "judgment": j, "raw": raw})
    scores = {cond: {c: sum(v) / len(v) for c, v in per_cond[cond].items()} for cond in per_cond}
    for cond in scores:
        scores[cond]["overall"] = sum(scores[cond][c] for c in crit) / len(crit)
    if len(votes) == 1 or votes[0] == votes[1]:
        winner = votes[0]
    elif "Tie" in votes:
        winner = votes[0] if votes[1] == "Tie" else votes[1]  # one decisive vote, one tie
    else:
        winner = "Tie"  # the two orders disagreed: position bias or a genuine tie
    return {"criteria": crit,
            "presentation_orders": [{"A": o, "B": ("adnova" if o == "baseline" else "baseline")} for o in orders],
            "votes": votes, "winner": winner, "scores": scores, "calls": calls}


# --------------------------------------------------------------------------------------
# Statistics and summary
# --------------------------------------------------------------------------------------
def sign_test_p(wins, losses):
    n = wins + losses
    if n == 0:
        return None
    k = min(wins, losses)
    tail = sum(math.comb(n, i) for i in range(0, k + 1)) / (2 ** n)
    return min(1.0, 2 * tail)


def paired_tests(diffs):
    out = {"sign_test_p": None, "wilcoxon_p": None, "paired_t_p": None}
    nz = [d for d in diffs if abs(d) > 1e-12]
    out["sign_test_p"] = sign_test_p(sum(d > 0 for d in nz), sum(d < 0 for d in nz))
    try:
        from scipy import stats
        if nz:
            try:
                out["wilcoxon_p"] = float(stats.wilcoxon(diffs).pvalue)
            except Exception:
                pass
        if len(diffs) > 1 and any(abs(d) > 1e-12 for d in diffs):
            out["paired_t_p"] = float(stats.ttest_rel(diffs, [0.0] * len(diffs)).pvalue)
    except ImportError:
        pass
    return out


def fmt_p(p):
    return "n/a" if p is None else (f"{p:.4f}" if p >= 0.0001 else "<0.0001")


def summarize(results, rounds):
    ok = [r for r in results if r.get("judge")]
    crit = (ok[0]["judge"]["criteria"] if ok else
            [c for c in CRITERIA if rounds == 2 or c != "feedback_responsiveness"])
    summary = {"n_briefs": len(results), "n_judged": len(ok), "criteria": {}}
    for c in crit + ["overall"]:
        if not ok:
            break
        b = [r["judge"]["scores"]["baseline"][c] for r in ok]
        a = [r["judge"]["scores"]["adnova"][c] for r in ok]
        mb, ma = sum(b) / len(b), sum(a) / len(a)
        diffs = [x - y for x, y in zip(a, b)]
        summary["criteria"][c] = {"baseline_mean": mb, "adnova_mean": ma, "delta": ma - mb,
                                  "pct_improvement": (100 * (ma - mb) / mb) if mb else None,
                                  **paired_tests(diffs)}
    wins = sum(r["judge"]["winner"] == "adnova" for r in ok)
    losses = sum(r["judge"]["winner"] == "baseline" for r in ok)
    ties = sum(r["judge"]["winner"] == "Tie" for r in ok)
    summary["wins"] = {"adnova": wins, "baseline": losses, "tie": ties,
                       "adnova_win_rate_excl_ties": wins / (wins + losses) if wins + losses else None,
                       "adnova_win_rate_incl_ties": (wins + 0.5 * ties) / len(ok) if ok else None,
                       "sign_test_p": sign_test_p(wins, losses)}
    for cond in ("baseline", "adnova"):
        lat = [r[cond]["latency_s"] for r in results if r.get(cond) and r[cond].get("latency_s") is not None]
        summary[f"{cond}_mean_latency_s"] = sum(lat) / len(lat) if lat else None
    return summary


def print_summary(summary, rounds):
    log("\n" + "=" * 98)
    log(f"AdNova ablation summary ({'Round 2, after one feedback round' if rounds == 2 else 'Round 1, first drafts'}); "
        f"{summary['n_judged']}/{summary['n_briefs']} briefs judged")
    log("=" * 98)
    log(f"{'Criterion':<28}{'Baseline':>10}{'AdNova':>10}{'Delta':>9}{'% chg':>9}{'Wilcoxon p':>13}{'t-test p':>11}{'sign p':>10}")
    for c, s in summary["criteria"].items():
        pct = "n/a" if s["pct_improvement"] is None else f"{s['pct_improvement']:+.1f}%"
        log(f"{c:<28}{s['baseline_mean']:>10.2f}{s['adnova_mean']:>10.2f}{s['delta']:>+9.2f}{pct:>9}"
            f"{fmt_p(s['wilcoxon_p']):>13}{fmt_p(s['paired_t_p']):>11}{fmt_p(s['sign_test_p']):>10}")
    w = summary["wins"]

    def pct(x):
        return "n/a" if x is None else f"{100 * x:.1f}%"
    log("-" * 98)
    log(f"Blind pairwise winner: AdNova {w['adnova']} | Baseline {w['baseline']} | Tie {w['tie']}")
    log(f"AdNova win rate excluding ties: {pct(w['adnova_win_rate_excl_ties'])}   "
        f"including ties (tie = 0.5): {pct(w['adnova_win_rate_incl_ties'])}   sign-test p: {fmt_p(w['sign_test_p'])}")
    for cond in ("baseline", "adnova"):
        v = summary.get(f"{cond}_mean_latency_s")
        log(f"Mean generation latency, {cond}: {'n/a' if v is None else f'{v:.1f}s'}")
    log("=" * 98)


def write_csv(results, path):
    crit = list(CRITERIA) + ["overall"]
    cols = ["eval_id", "product_name", "ad_type", "winner", "votes", "feedback", "error"]
    for cond in ("baseline", "adnova"):
        cols += [f"{cond}_{c}" for c in crit] + [f"{cond}_latency_s"]
    with open(path, "w", newline="", encoding="utf-8") as f:
        wr = csv.DictWriter(f, fieldnames=cols)
        wr.writeheader()
        for r in results:
            row = {"eval_id": r["eval_id"], "product_name": r["brief"]["product_name"], "ad_type": r["ad_type"],
                   "error": r.get("error", "")}
            fb = (r.get("baseline") or {}).get("feedback_given")
            row["feedback"] = fb["feedback"] if fb else ""
            if r.get("judge"):
                row["winner"] = r["judge"]["winner"]
                row["votes"] = "/".join(r["judge"]["votes"])
                for cond in ("baseline", "adnova"):
                    for c, v in r["judge"]["scores"][cond].items():
                        row[f"{cond}_{c}"] = round(v, 3)
            for cond in ("baseline", "adnova"):
                if r.get(cond):
                    row[f"{cond}_latency_s"] = r[cond].get("latency_s")
            wr.writerow(row)


# --------------------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------------------
def parse_args():
    p = argparse.ArgumentParser(description="Ablation: plain GPT-4 baseline vs full AdNova (memory + reflection).")
    p.add_argument("--repo", default=os.getcwd(), help="AdNova repo root (default: current folder)")
    p.add_argument("--briefs", default=None, help="Briefs JSON (default: eval_briefs.json next to this script)")
    p.add_argument("--limit", type=int, default=None, help="Only run the first N briefs")
    p.add_argument("--rounds", type=int, choices=[1, 2], default=2,
                   help="2 = first draft + feedback + revision (default); 1 = first drafts only")
    p.add_argument("--variations", type=int, default=3, help="Ad variations per draft (AdNova caps at 5)")
    p.add_argument("--feedback-mode", choices=["fixed", "llm"], default="fixed",
                   help="fixed = simulated_feedback from the briefs file (same text for both conditions); "
                        "llm = a simulated client critiques each condition's own draft")
    p.add_argument("--judge", choices=["anthropic", "openai"], default="anthropic")
    p.add_argument("--judge-model", default=None,
                   help="Default: claude-sonnet-4-20250514 (anthropic) or gpt-4o (openai)")
    p.add_argument("--double-judge", dest="double_judge", action="store_true", default=True,
                   help="Judge each pair twice with A/B swapped (default)")
    p.add_argument("--single-judge", dest="double_judge", action="store_false", help="Judge each pair once")
    p.add_argument("--seed", type=int, default=2026, help="Seed for the blind A/B order")
    p.add_argument("--skip-media", dest="skip_media", action="store_true", default=True,
                   help="Skip AdNova image/video generation (default)")
    p.add_argument("--with-media", dest="skip_media", action="store_false",
                   help="Also run AdNova image generation (not judged; only text is judged)")
    p.add_argument("--no-strategy", dest="use_strategy", action="store_false", default=True,
                   help="Do not pass the reflection strategy into regeneration")
    p.add_argument("--no-faiss", dest="use_faiss", action="store_false", default=True,
                   help="Do not pass FAISS-retrieved memories into regeneration")
    p.add_argument("--out-dir", default=None, help="Where to write results (default: ./eval_output)")
    p.add_argument("--dry-run", action="store_true", help="Validate the harness with mock outputs, no API calls")
    return p.parse_args()


def main():
    args = parse_args()
    briefs_path = args.briefs or os.path.join(SCRIPT_DIR, "eval_briefs.json")
    if not os.path.exists(briefs_path) and os.path.exists("eval_briefs.json"):
        briefs_path = "eval_briefs.json"
    items = load_briefs(briefs_path)
    if args.limit:
        items = items[:args.limit]
    problems = validate_briefs(items)
    log(f"Loaded {len(items)} briefs from {briefs_path}")
    for pr in problems:
        log(f"  NOTE {pr}")
    if args.dry_run and items:
        sample = items[0]
        log("\n[dry-run] Example baseline Round 1 prompt:\n" + "-" * 60)
        log(baseline_round1_prompt(sample["brief"], sample["ad_type"], args.variations))
        log("-" * 60)

    out_dir = os.path.abspath(args.out_dir or os.path.join(os.getcwd(), "eval_output"))
    os.makedirs(out_dir, exist_ok=True)
    sandbox_root = tempfile.mkdtemp(prefix="adnova_eval_")

    runner = AdNovaRunner(args.repo, sandbox_root, args.variations, args.rounds, args.use_strategy,
                          args.use_faiss, args.skip_media, args.dry_run)
    runner.setup()

    if args.dry_run:
        gen_client, judge, judge_model = MockChat("mock-gpt-4"), MockChat("mock-judge"), "mock-judge"
    else:
        if not os.environ.get("OPENAI_API_KEY"):
            runner.teardown()
            raise SystemExit("OPENAI_API_KEY is not set (needed for GPT-4 generation and AdNova).")
        judge_model = args.judge_model or ("claude-sonnet-4-20250514" if args.judge == "anthropic" else "gpt-4o")
        if args.judge == "anthropic" and not os.environ.get("ANTHROPIC_API_KEY"):
            runner.teardown()
            raise SystemExit("ANTHROPIC_API_KEY is not set. Set it, or run with --judge openai.")
        try:
            judge = AnthropicChat(judge_model) if args.judge == "anthropic" else OpenAIChat(judge_model)
        except ImportError as e:
            runner.teardown()
            raise SystemExit(f"Missing package for --judge {args.judge}: {e}. For Anthropic: pip install anthropic")
        gen_client = OpenAIChat(runner.model_label)

    def feedback_fn(item, round1_text):
        return simulated_client_feedback(item, round1_text, args.feedback_mode, gen_client)

    results = []
    try:
        for idx, item in enumerate(items, 1):
            log(f"\n[{idx}/{len(items)}] {item['eval_id']} - {item['brief']['product_name']} ({item['ad_type']})")
            rec = {"eval_id": item["eval_id"], "ad_type": item["ad_type"], "brief": item["brief"]}
            try:
                order = ["baseline", "adnova"]
                random.Random(stable_int(args.seed, item["eval_id"], "run")).shuffle(order)
                for cond in order:
                    if cond == "baseline":
                        rec["baseline"] = run_baseline(item, gen_client, args.variations, args.rounds, feedback_fn)
                    else:
                        rec["adnova"] = runner.run(item, feedback_fn)
                outs = {"baseline": format_variations(rec["baseline"]["final_variations"]),
                        "adnova": format_variations(rec["adnova"]["final_variations"]),
                        "feedback": rec["baseline"].get("feedback_given")}
                rec["judge"] = blind_judge(item, outs, judge, args.seed, args.rounds, args.double_judge)
                log(f"  winner: {rec['judge']['winner']}  votes: {rec['judge']['votes']}  "
                    f"overall baseline {rec['judge']['scores']['baseline']['overall']:.2f} / "
                    f"adnova {rec['judge']['scores']['adnova']['overall']:.2f}")
            except Exception as e:
                rec["error"] = f"{type(e).__name__}: {e}"
                log(f"  ERROR: {rec['error']}")
                if args.dry_run:
                    traceback.print_exc()
            results.append(rec)
    finally:
        runner.teardown()
        shutil.rmtree(sandbox_root, ignore_errors=True)

    summary = summarize(results, args.rounds)
    meta = {"created_at": datetime.now().isoformat(), "dry_run": args.dry_run, "rounds": args.rounds,
            "seed": args.seed, "judge": "mock" if args.dry_run else args.judge, "judge_model": judge_model,
            "double_judge": args.double_judge, "feedback_mode": args.feedback_mode,
            "variations": args.variations, "skip_media": args.skip_media,
            "use_strategy": args.use_strategy, "use_faiss": args.use_faiss, "briefs_file": briefs_path}
    with open(os.path.join(out_dir, "eval_results.json"), "w", encoding="utf-8") as f:
        json.dump({"meta": meta, "summary": summary, "results": results}, f, indent=2, default=str)
    write_csv(results, os.path.join(out_dir, "eval_summary.csv"))
    print_summary(summary, args.rounds)
    log(f"\nWrote {os.path.join(out_dir, 'eval_results.json')} and {os.path.join(out_dir, 'eval_summary.csv')}")
    if args.dry_run:
        errs = [r for r in results if r.get("error")]
        log(f"[dry-run] finished with {len(errs)} errors. Mock scores are random placeholders, not real results.")
        return 1 if errs else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
