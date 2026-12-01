#!/usr/bin/env python3
"""Memory retrieval system for the memeval PMB-style suite (make.fun program/v1 form).

Reads one case from /input/<id>.in (JSON: {"events": [...], "request": {...}})
and writes ranked evidence ids to /output/<id>.out (JSON array, best first,
[] when nothing supports the query). Paths honour MAKEFUN_INPUT_DIR /
MAKEFUN_OUTPUT_DIR when set (local testing), defaulting to /input and /output.

Method (deterministic, stdlib-only, offline):
  1. Eligibility filter implementing the suite's gold rule: the asking user's
     own events only; never superseded/archived, resolved, open questions,
     pinned facts, or user:universal scope; scope must share a domain with
     the query (an event with no scope is in every scope).
  2. Field-weighted BM25 over canonical_name, aliases and content, with
     exact-phrase boosts, light stemming, guarded fuzzy matching for typos
     (insert/delete/transpose; substitutions only for long tokens, so
     near-miss entities such as "mango" or "k9s" do not match), and a small
     general synonym table for question-word bridging.
  3. Supersession transfer: a strong match on a superseded belief transfers
     to the end of its superseded_by chain when that successor is eligible.
  4. Relation expansion through participants links.
  5. An abstention gate: when the best eligible evidence is weak (low score,
     low query coverage, no entity mention) the system returns [] instead of
     guessing, matching the suite's empty-result cases.
Mention of a rejected alternative (Express, Jest, class hierarchies) still
retrieves the belief that rejects it, because aliases and content name those
alternatives; negation in the query is therefore not penalised.
"""

import json
import math
import os
import re
import sys

STOP = set(
    "a an the is are was were be been to of for from in on at and or as by with "
    "my me i we our you your it this that these those how what why when where "
    "should would can could do does did about any all so use using us its into "
    "has have had tell give please which who whom whose there here than then "
    "will just like get got".split()
)

# Words that ask about the memory store itself rather than naming evidence.
META = set(
    "preference preferences decision decisions question questions stack tools "
    "tool overview summary summarize summarise unresolved open know working "
    "worked everything anything something".split()
)

# Small general synonym table for bridging question words to statement words.
SYNONYMS = {
    "live": ["moved", "reside", "living", "home"],
    "lives": ["moved", "reside", "living", "home"],
    "living": ["moved", "reside", "home"],
    "city": ["town"],
    "job": ["work", "occupation"],
    "work": ["job"],
    "buy": ["bought", "purchase"],
    "bought": ["buy", "purchase"],
    "price": ["cost"],
    "cost": ["price"],
    "fail": ["failure", "fails", "failed"],
    "failure": ["fail", "fails"],
    "deploy": ["deployment", "deploys", "deployed"],
    "deployment": ["deploy", "deploys"],
    "config": ["configure", "configuration"],
    "configure": ["config", "configuration"],
    "setup": ["configure", "config"],
    "handle": ["handling", "handled"],
    "handling": ["handle"],
    "error": ["errors"],
    "errors": ["error"],
    "depend": ["depends", "dependency", "dependencies"],
    "depends": ["depend", "dependency"],
    "dependency": ["depends", "dependencies"],
    "dependencies": ["dependency", "depends"],
    "pattern": ["patterns"],
    "patterns": ["pattern"],
    "type": ["types", "typing"],
    "types": ["type"],
    "typing": ["types", "type"],
    "structure": ["structured"],
    "structured": ["structure"],
    "component": ["components"],
    "components": ["component"],
    "service": ["services"],
    "services": ["service"],
    "message": ["messages"],
    "messages": ["message"],
    "failures": ["failure", "fail"],
    "down": ["fails", "failure"],
    "replay": ["replayed"],
    "secret": ["secrets"],
    "secrets": ["secret"],
    "pod": ["pods"],
    "pods": ["pod"],
    "collection": ["collections"],
    "collections": ["collection"],
    "class": ["classes"],
    "hierarchy": ["hierarchies"],
    "hierarchies": ["hierarchy"],
    "return": ["returns"],
    "returns": ["return"],
    "throw": ["thrown", "exceptions"],
    "exception": ["exceptions"],
    "exceptions": ["exception"],
    "chapter": ["chapters"],
    "rule": ["rules"],
    "rules": ["rule"],
    "viewpoint": ["perspective", "pov"],
    "perspective": ["viewpoint", "pov"],
    "want": ["wants"],
    "explain": ["explains"],
    "hooks": ["hook"],
    "depth": ["level", "expertise"],
    "level": ["depth"],
    "schema": ["schemas"],
    "model": ["models"],
    "cache": ["caching"],
    "strategy": ["strategies"],
    "migration": ["migrate", "migrating"],
    "path": ["migration"],
    "scheduling": ["schedule", "schedules"],
    "schedule": ["scheduling", "schedules"],
    "schedules": ["schedule"],
    "architecture": ["structure"],
    "repository": ["repo"],
    "repo": ["repository"],
    "layer": ["layers"],
    "layers": ["layer"],
    "suggest": ["recommend"],
    "recommend": ["suggest"],
    "good": ["best"],
    "user": ["users"],
    "users": ["user"],
}

TOKEN_RE = re.compile(r"[a-z0-9]+")
RAW_TOKEN_RE = re.compile(r"[a-z0-9]+(?:[.\-][a-z0-9]+)*")


def tokenize(text):
    """Lowercase alphanumeric tokens plus squashed forms of dotted/hyphenated tokens."""
    text = (text or "").lower()
    out = []
    for raw in RAW_TOKEN_RE.findall(text):
        parts = TOKEN_RE.findall(raw)
        out.extend(parts)
        if len(parts) > 1:
            out.append("".join(parts))
    return out


def stem(word):
    w = word
    if len(w) > 4 and w.endswith("ies"):
        w = w[:-3] + "y"
    elif len(w) > 5 and w.endswith("ing"):
        w = w[:-3]
        if len(w) > 3 and w[-1] == w[-2]:
            w = w[:-1]
        elif len(w) >= 3 and w[-1] not in "aeiouwy" and w[-2] in "aeiou" and w[-3] not in "aeiou":
            w = w + "e"  # typing -> type, writing -> write
    elif len(w) > 4 and w.endswith("ed"):
        w = w[:-2]
    elif len(w) > 3 and w.endswith("es"):
        w = w[:-2]
    elif len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        w = w[:-1]
    if len(w) > 4 and w.endswith("e"):
        w = w[:-1]  # handle -> handl, type stays (len 4)
    return w


def truthy(v):
    if v is None or v is False:
        return False
    if isinstance(v, str):
        low = v.strip().lower()
        if low in ("", "false", "no", "0", "null", "none"):
            return False
        return True
    if isinstance(v, (list, tuple, dict)):
        return len(v) > 0
    return bool(v)


def is_open_question(attrs):
    t = str((attrs or {}).get("type") or "").lower()
    norm = re.sub(r"[^a-z]+", "_", t).strip("_")
    return norm == "open_question" or ("open" in norm and "question" in norm)


def scope_list(attrs):
    sc = (attrs or {}).get("scope")
    if isinstance(sc, list):
        return [s for s in sc if isinstance(s, str)]
    if isinstance(sc, str):
        return [sc]
    return None


def is_eligible(event, request):
    if event.get("owner") != request.get("user"):
        return False
    attrs = event.get("attributes") or {}
    if truthy(attrs.get("superseded_by")):
        return False
    if attrs.get("epistemic_status") in ("superseded", "archived"):
        return False
    if truthy(attrs.get("resolved_at")):
        return False
    if is_open_question(attrs):
        return False
    if truthy(attrs.get("pinned")):
        return False
    sc = scope_list(attrs)
    if sc is not None:
        domains = [s for s in sc if s != "user:universal"]
        if not domains:
            return False
        qs = request.get("scope") or []
        if qs and not (set(domains) & set(qs)):
            return False
    return True


def is_superseded(event):
    attrs = event.get("attributes") or {}
    return truthy(attrs.get("superseded_by")) or attrs.get("epistemic_status") in (
        "superseded",
        "archived",
    )


def scope_compatible(event, request):
    """Scope test used for supersession sources (state checks skipped)."""
    if event.get("owner") != request.get("user"):
        return False
    sc = scope_list(event.get("attributes") or {})
    if sc is not None:
        domains = [s for s in sc if s != "user:universal"]
        if not domains:
            return False
        qs = request.get("scope") or []
        if qs and not (set(domains) & set(qs)):
            return False
    return True


def damerau1(a, b):
    """True when a,b differ by one insert/delete/transpose (no substitution)."""
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if la == lb:
        diff = [i for i in range(la) if a[i] != b[i]]
        if len(diff) == 2:
            i, j = diff
            return j == i + 1 and a[i] == b[j] and a[j] == b[i]
        return False
    if la > lb:
        a, b, la, lb = b, a, lb, la
    i = j = 0
    skipped = False
    while i < la and j < lb:
        if a[i] == b[j]:
            i += 1
            j += 1
        elif not skipped:
            skipped = True
            j += 1
        else:
            return False
    return True


def substitution1(a, b):
    if len(a) != len(b):
        return False
    return sum(1 for x, y in zip(a, b) if x != y) == 1


def fuzzy_match(q, v):
    if q == v:
        return False
    if len(q) >= 4 and len(v) >= 4 and damerau1(q, v):
        return True
    if len(q) >= 4 and len(v) >= 4 and abs(len(q) - len(v)) <= 3:
        if v.startswith(q) or q.startswith(v):
            return True
    if len(q) >= 8 and len(v) >= 8 and q[0] == v[0] and substitution1(q, v):
        return True
    return False


class Doc:
    __slots__ = (
        "event", "name_tokens", "alias_tokens", "content_tokens",
        "alias_phrases", "name_phrase", "all_tokens", "stems",
        "single_alias_tokens",
    )

    def __init__(self, event):
        self.event = event
        attrs = event.get("attributes") or {}
        name = str(attrs.get("canonical_name") or "")
        self.name_tokens = tokenize(name.replace("_", " "))
        if name:
            squashed = "".join(self.name_tokens)
            if squashed and squashed not in self.name_tokens:
                self.name_tokens.append(squashed)
        self.name_phrase = [t for t in tokenize(name.replace("_", " ")) if t not in STOP]
        aliases = attrs.get("aliases") or []
        self.alias_tokens = []
        self.alias_phrases = []
        self.single_alias_tokens = set()
        for a in aliases:
            if isinstance(a, str):
                toks = tokenize(a)
                self.alias_tokens.extend(toks)
                phrase = [t for t in toks if t not in STOP]
                if phrase:
                    self.alias_phrases.append(phrase)
                    if len(phrase) == 1:
                        self.single_alias_tokens.add(phrase[0])
        self.content_tokens = tokenize(event.get("content") or "")
        self.all_tokens = set(self.name_tokens) | set(self.alias_tokens) | set(self.content_tokens)
        self.stems = {stem(t) for t in self.all_tokens}


def contains_phrase(query_tokens, phrase):
    if not phrase or len(phrase) > len(query_tokens):
        return False
    n = len(phrase)
    return any(query_tokens[i:i + n] == phrase for i in range(len(query_tokens) - n + 1))


def retrieve(events, request):
    query = request.get("query") or ""
    if not query.strip():
        return []
    top_k = int((request.get("budget") or {}).get("top_k", 10) or 10)

    q_tokens_all = tokenize(query)
    q_content = [t for t in q_tokens_all if t not in STOP]
    if not q_content:
        return []
    # Domain names (code, writing, ...) name a scope, not evidence: a query
    # token that merely repeats a domain word carries no retrieval signal.
    domain_words = set()
    for s in request.get("scope") or []:
        if isinstance(s, str) and ":" in s:
            domain_words.add(s.split(":", 1)[1])
    for e in events:
        for s in scope_list(e.get("attributes") or {}) or []:
            if ":" in s:
                domain_words.add(s.split(":", 1)[1])
    domain_words.discard("universal")
    q_evidence = [t for t in q_content if t not in META and t not in domain_words]
    if not q_evidence:
        return []

    owner_events = [e for e in events if e.get("owner") == request.get("user")]
    if not owner_events:
        return []
    docs = {e["id"]: Doc(e) for e in owner_events}

    # IDF over the owner's events (all fields pooled for df).
    n = float(len(owner_events))
    df = {}
    for d in docs.values():
        for t in d.all_tokens:
            df[t] = df.get(t, 0) + 1

    def idf(t):
        return math.log(1.0 + (n - df.get(t, 0) + 0.5) / (df.get(t, 0) + 0.5))

    vocab = sorted(df.keys())  # sorted: expansion order must not depend on hash seed
    vocab_set = set(vocab)
    avg_content_len = (
        sum(len(d.content_tokens) for d in docs.values()) / max(1, len(docs))
    ) or 1.0

    # Query expansion: stems, synonyms, fuzzy candidates for unmatched tokens.
    stem_index = {}
    for v in vocab:
        stem_index.setdefault(stem(v), []).append(v)
    q_unique = sorted(set(q_evidence))
    expansions = {}  # qtoken -> list of (matched_token, weight, kind)
    for q in q_unique:
        matched = []
        if q in vocab_set:
            matched.append((q, 1.0, "exact"))
        for v in stem_index.get(stem(q), []):
            if v != q:
                matched.append((v, 0.8, "stem"))
        for syn in SYNONYMS.get(q, []):
            if syn in vocab_set and syn != q:
                matched.append((syn, 0.55, "synonym"))
            elif syn not in vocab_set:
                for v in stem_index.get(stem(syn), []):
                    matched.append((v, 0.45, "synonym"))
        if q not in vocab_set and not any(k == "stem" for _, _, k in matched):
            for v in vocab:
                if fuzzy_match(q, v):
                    matched.append((v, 0.65, "fuzzy"))
        # dedupe keeping best weight
        best = {}
        for v, w, k in matched:
            if v not in best or w > best[v][0]:
                best[v] = (w, k)
        expansions[q] = [(v, w, k) for v, (w, k) in sorted(best.items())]

    def score_doc(d):
        total = 0.0
        mention = False
        matched_q = set()
        name_set = set(d.name_tokens)
        alias_set = set(d.alias_tokens)
        content_counts = {}
        for t in d.content_tokens:
            content_counts[t] = content_counts.get(t, 0) + 1
        len_norm = 0.25 + 0.75 * (len(d.content_tokens) / avg_content_len)
        for q in q_unique:
            best_contrib = 0.0
            q_mention = False
            for v, w, kind in expansions[q]:
                field_tf = 0.0
                if v in alias_set:
                    # A lone token of a multiword alias ("chapter" in
                    # "chapter 7") is weak evidence and not an entity
                    # mention by itself; single-token aliases are strong,
                    # and full phrases earn their own boost below.
                    if v in d.single_alias_tokens:
                        field_tf += 3.0
                        q_mention = True
                    else:
                        field_tf += 1.6
                if v in name_set:
                    field_tf += 2.5
                    if df.get(v, 0) <= 3:
                        q_mention = True
                tf = content_counts.get(v, 0)
                if tf:
                    field_tf += tf / len_norm
                if field_tf > 0:
                    contrib = idf(v) * w * (field_tf * 2.5 / (field_tf + 1.5))
                    if contrib > best_contrib:
                        best_contrib = contrib
                    if kind in ("exact", "fuzzy") and q_mention:
                        mention = True
            if best_contrib > 0:
                total += best_contrib
                matched_q.add(q)
        # phrase boosts (matched on stopword-filtered query tokens, so
        # "point of view" matches the alias phrase [point, view])
        for phrase in d.alias_phrases:
            if len(phrase) >= 2 and contains_phrase(q_content, phrase):
                total += 2.2
                mention = True
                for t in phrase:
                    if t in q_unique:
                        matched_q.add(t)
        if len(d.name_phrase) >= 2 and contains_phrase(q_content, d.name_phrase):
            total += 1.8
            mention = True
        return total, mention, matched_q

    scored = {}
    for eid, d in docs.items():
        s, m, mq = score_doc(d)
        scored[eid] = {"score": s, "mention": m, "matched": mq}

    eligible_ids = [e["id"] for e in owner_events if is_eligible(e, request)]
    eligible_set = set(eligible_ids)

    # Supersession transfer.
    by_id = {e["id"]: e for e in events}
    for e in owner_events:
        if not is_superseded(e) or not scope_compatible(e, request):
            continue
        src = scored[e["id"]]
        if src["score"] <= 0:
            continue
        cur = e
        seen = set()
        target = None
        while True:
            nxt = (cur.get("attributes") or {}).get("superseded_by")
            if isinstance(nxt, list):
                nxt = nxt[0] if nxt else None
            if not nxt or nxt in seen or nxt not in by_id:
                break
            seen.add(nxt)
            cur = by_id[nxt]
            target = cur
            if not is_superseded(cur):
                break
        if target is not None and target["id"] in eligible_set:
            t = scored[target["id"]]
            t["score"] += 0.85 * src["score"]
            t["mention"] = t["mention"] or src["mention"]
            t["matched"] = t["matched"] | src["matched"]

    # Relation expansion via participants.
    base = {eid: scored[eid]["score"] for eid in eligible_ids}
    for eid in eligible_ids:
        attrs = by_id[eid].get("attributes") or {}
        parts = attrs.get("participants") or []
        if not isinstance(parts, list):
            continue
        for p in parts:
            if p in eligible_set:
                scored[p]["score"] += 0.3 * base[eid]
                if base[eid] > 0 and scored[eid]["mention"]:
                    scored[p]["mention"] = scored[p]["mention"] or False
                scored[eid]["score"] += 0.3 * base[p]

    if not eligible_ids:
        return []

    def sort_key(eid):
        e = by_id[eid]
        return (-scored[eid]["score"], int(e.get("sequence", 0)), eid)

    ranked = sorted(eligible_ids, key=sort_key)
    top = ranked[0]
    s1 = scored[top]["score"]
    s2 = scored[ranked[1]]["score"] if len(ranked) > 1 else 0.0
    coverage1 = len(scored[top]["matched"]) / max(1, len(q_unique))
    union_matched = set()
    for eid in ranked[:3]:
        union_matched |= scored[eid]["matched"]
    union_coverage = len(union_matched) / max(1, len(q_unique))
    mention1 = scored[top]["mention"]

    if os.environ.get("MEMSYS_DEBUG"):
        print(
            f"feat s1={s1:.2f} s2={s2:.2f} cov1={coverage1:.2f} "
            f"ucov={union_coverage:.2f} mention={mention1} nq={len(q_unique)} "
            f"top={(by_id[top].get('attributes') or {}).get('canonical_name')}",
            file=sys.stderr,
        )

    # Abstention gate. Paths, from most to least specific:
    #  strong: an entity mention (single-token alias, canonical name, full
    #          alias phrase, or a fuzzy typo of one) with real score behind it.
    #  broad:  no clean mention, but the best evidence covers most of the
    #          query's evidence tokens with a high score.
    #  multi:  several beliefs jointly cover the query (multi-entity asks).
    #  tiny:   in a very small memory IDF collapses, so a clear winner with
    #          partial coverage is accepted on margin instead of raw score.
    strong = mention1 and s1 >= 2.0
    broad = s1 >= 4.2 and coverage1 >= 0.6
    multi = union_coverage >= 0.65 and s1 >= 3.5 and coverage1 >= 0.4
    tiny = (
        len(owner_events) <= 8
        and s1 > 0
        and s1 >= 3.0 * s2 + 0.1
        and coverage1 >= 0.3
    )
    if not (strong or broad or multi or tiny):
        return []

    # Shadow guard: when the query's entity clearly belongs to a tier that
    # is never retrieved evidence (a pinned fact, an open question, or a
    # resolved item) and that ineligible match dwarfs the best eligible
    # one, the query speaks only to that tier and the correct answer is [].
    # Superseded beliefs are excluded (their signal is handled by transfer)
    # and so are user:universal persona facts (a query about expertise can
    # still retrieve domain evidence).
    shadow_score = 0.0
    shadow_mention = False
    for e in owner_events:
        if e["id"] in eligible_set or is_superseded(e):
            continue
        attrs = e.get("attributes") or {}
        if not (truthy(attrs.get("pinned")) or is_open_question(attrs) or truthy(attrs.get("resolved_at"))):
            continue
        sc = scope_list(attrs)
        if sc is not None and not [s for s in sc if s != "user:universal"]:
            continue
        sh = scored[e["id"]]
        if sh["score"] > shadow_score:
            shadow_score = sh["score"]
            shadow_mention = sh["mention"]
    if shadow_mention and shadow_score >= 2.0 and shadow_score >= 1.3 * s1 + 0.5:
        return []
    return ranked[:top_k]


def main():
    input_dir = os.environ.get("MAKEFUN_INPUT_DIR", "/input")
    output_dir = os.environ.get("MAKEFUN_OUTPUT_DIR", "/output")
    names = sorted(f for f in os.listdir(input_dir) if f.endswith(".in"))
    os.makedirs(output_dir, exist_ok=True)
    for name in names:
        with open(os.path.join(input_dir, name), "r", encoding="utf-8") as fh:
            case = json.load(fh)
        result = retrieve(case.get("events", []), case.get("request", {}))
        out_name = name[:-3] + ".out"
        with open(os.path.join(output_dir, out_name), "w", encoding="utf-8") as fh:
            json.dump(result, fh)


if __name__ == "__main__":
    main()
