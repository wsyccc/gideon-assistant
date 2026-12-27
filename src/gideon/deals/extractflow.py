# -*- coding: utf-8 -*-
"""Deals extraction · how one message goes (LangGraph graph; design: docs/design/deals-extract-search.md).

`extract.extract` used to be one big function: extract -> read links / search once for missing fields -> fill. Extraction now "searches, reads, judges, verifies", with branches and fallbacks, hence a graph:

    preread  WeChat official account / USCreditCards101 / DoC article links forwarded to the group are read into materials first (reason recorded if unreadable, ⛔ not treated as no article)
    extract  the model extracts offers from the materials and gives per-source queries, contradicting claims and doubtful terms (code checks sources, amounts, dates, quoted wording)
    search   search + read by registered source (queries checked by code: merchant name present, country word completed), results pre-filtered by merchant name
    fill     the model judges each result for being the same thing (unrelated ones dropped), fills missing fields and rules on contradictions citing only same-thing materials
    settle   unresolved contradictions: field cleared + the point written into caveats (entry stays unverified); doubtful terms recorded too

Every external action (read page / search / model) is injected; the graph itself neither networks nor writes the DB; rec is what `ingest.process` stores (same shape as before + new keys).
"""
from __future__ import annotations

from datetime import date
from typing import TypedDict

from ..adapters import flowgraph as FG
from . import exread as E
from . import exsearch as S
from . import extract as X
from . import jargon as J

PAGE_CAP = 6_000                # max chars of a pre-read article given to the model (ordinary fill pages: PAGE_TEXT_MAX)


PRE_LABEL = "转发的文章"           # label prefix of pre-read materials (only these are deduped against search fills)


class State(TypedDict, total=False):
    mats: list              # materials (pre-read ones get appended)
    base: int               # number of original materials (pre-read ones start at base+1)
    rec: dict               # result handed to ingest.process
    data: dict | None       # checked result of the first extraction
    offers: list
    gaps: dict
    conflicts: list
    doubts: list
    new: list               # materials newly given to the fill pass
    verdict: str            # conclusion of the previous step (routing looks only at this)


class Flow:
    def __init__(self, *, agent, cat, known, today: date, enrich=None, read_article=None, registry=None, log=print, links=None, note_jargon=True, known_fn=None):
        self.agent, self.cat, self.known, self.today = agent, cat, known, today
        self.links = links      # article links to pre-read (the caller finds them in the **unredacted** text: scrub_for_cloud truncates long link parameters and the WeChat article can't be read); None = find in mats
        self.enrich, self.read_article, self.log = enrich, read_article, log
        self.reg = registry
        self.known_fn = known_fn   # after pre-reading, look up existing KB entries again over all materials (the merchant may appear only in the article; ⛔ without the number a duplicate gets created)
        self.note_jargon = note_jargon   # False = replay (display only): ⛔ don't write new terms into the shared lookup queue

    # ---------------- nodes
    def preread(self, s: State) -> State:
        """Read forwarded article links into materials first (so the first extraction sees the text); record the reason if unreadable."""
        mats = list(s["mats"])
        reads = []
        urls = (self.links if self.links is not None else E.share_links(mats, self.reg)) if self.reg and self.read_article else []
        for u in urls:
            try:
                p = self.read_article(u) or {}
            except Exception as e:  # one unreadable article only loses that article
                p = {"error": f"{type(e).__name__}: {str(e)[:100]}"}
            ok = bool(p.get("text")) and not p.get("error")
            reads.append({"url": u, "ok": ok, "title": str(p.get("title") or "")[:120], "chars": len(p.get("text") or ""),
                          "reason": "" if ok else str(p.get("error") or p.get("reason") or "没读到正文"),
                          "images": int(p.get("images") or 0)})
            if ok:
                label = f"{PRE_LABEL}{('(' + p['author'] + ')') if p.get('author') else ''} · {p.get('title') or ''}"
                new = X.cloud_safe([{"n": len(mats) + 1, "url": E.provenance_url(p.get("url") or u), "label": label,
                                     "text": X._cap(p["text"], PAGE_CAP)}])
                mats += new
                if self.known_fn is not None:
                    try:
                        self.known = {**self.known, **(self.known_fn(mats) or {})}
                    except Exception as e:  # a failed re-lookup only means no more existing entries found
                        self.log(f"re-lookup of existing entries after pre-read failed: {type(e).__name__}: {str(e)[:100]}")
            else:
                self.log(f"pre-read article not read: {u[:80]} ({reads[-1]['reason'][:80]})")
        return {"mats": mats, "rec": {"reads": reads}}

    def extract(self, s: State) -> State:
        """First extraction: checked by `X.check`; failed / not an offer -> routing goes straight to closing."""
        mats, rec0 = s["mats"], s.get("rec") or {}
        table = S.source_table(self.reg) if self.reg else ""
        data, note = self.agent(X.prompt(mats, self.cat, self.known, self.today, table),
                                lambda d: X.check(d, mats, self.cat, self.known, self.today), X.KEYS)
        rec = {"ok": data is not None, "why": "" if data is not None else note, "note": note, "offers": [], "pages": [],
               "fill_note": "", "reads": rec0.get("reads") or [], "queries": [], "dropped": [], "conflicts": [], "doubts": [],
               "unread_images": sum(X.IMAGE_UNREAD in str(m.get("text") or "") for m in mats),
               "materials": [{"n": m["n"], "url": m["url"], "label": m["label"][:200]} for m in mats]}
        if data is None:
            return {"rec": rec, "verdict": "failed"}
        data = X.clean_json(data)
        if self.note_jargon and isinstance(data.get("unsure"), list) and data["unsure"]:   # unknown jargon goes to the lookup queue (with the context it appeared in)
            rec["jargon"] = J.note_safe(data["unsure"], X.material_text(mats), task="deals-extract", log=self.log)
        by_n = {m["n"]: m for m in mats}
        offers = [X.order_src(X.normalize(o), by_n) for o in data["offers"]]
        gaps = {i: X.missing(o) for i, o in enumerate(offers) if X.missing(o) and not o["says_ended"]}   # do not spend quota filling ended offers
        conflicts = X.clean_conflicts(data.get("conflicts"))
        rec["doubts"] = [" ".join(d.split()) for d in data.get("doubts") or []]
        reads = rec["reads"]
        if not offers and reads and not any(r["ok"] for r in reads):   # only forwarded links and the article unread: not "no offer", read again next round (⛔ recording skipped means never re-read)
            rec["ok"], rec["why"] = False, "转发的文章没读到(" + ";".join(r["reason"][:60] for r in reads) + "),不能判没有 offer,下轮再试"
            return {"rec": rec, "verdict": "failed"}
        verdict = "none" if not offers else ("need" if (gaps or conflicts) and self.enrich is not None else "ready")
        return {"rec": rec, "data": data, "offers": offers, "gaps": gaps, "conflicts": conflicts, "verdict": verdict}

    def _one_query(self, data: dict, queries: list) -> str:
        """The old single query; when the model only gave queries (registry unreadable, prompt without the query key) use the first one's words."""
        q = str(data.get("query") or "")
        if not q and not self.reg and queries and isinstance(queries[0], dict):       # with a readable registry, a query rejected by per-source search means no search, ⛔ don't use it for generic search
            q = str(queries[0].get("q") or "")
        return q

    def search(self, s: State) -> State:
        """Fill: read lookups, search by source (queries checked by code), old single query as fallback. An error only means this step fills nothing."""
        data, mats, rec = s["data"], s["mats"], s["rec"]
        queries = data.get("queries") if isinstance(data.get("queries"), list) else []
        trace: list = []
        kw = {"queries": queries, "trace": trace} if queries and self.reg else {}
        try:
            # pass the query through untruncated (⛔ don't cut here: a half email / number would escape redaction; enrich redacts and trims together)
            pages = [p for p in self.enrich(X.good_lookups(data.get("lookups"), mats), self._one_query(data, queries), s["offers"], **kw)
                     if p.get("text")]
        except Exception as e:  # fill is best effort: on fetch / search errors, store the first-pass result
            self.log(f"fill pass failed: {type(e).__name__}: {str(e)[:160]}")
            pages = []
        have = {E.provenance_url(m["url"]) for m in mats if str(m.get("label") or "").startswith(PRE_LABEL)}
        pages = [p for p in pages if E.provenance_url(str(p.get("url") or "")) not in have]       # pre-read articles are not numbered again as "new evidence"
        rec = {**rec, "queries": trace,
               "pages": [{k: p.get(k) for k in ("url", "title", "kind", "fetched_at", "source")} for p in pages]}
        if not pages:
            return {"rec": rec, "new": [], "verdict": "nothing"}
        new = X.cloud_safe(X.page_materials(pages, max(m["n"] for m in mats) + 1))
        for m, p in zip(new, pages):
            if p.get("source"):
                m["label"] = f"{p['source']} · {m['label']}"
        return {"rec": rec, "new": new, "verdict": "found"}

    def fill(self, s: State) -> State:
        """Second model call: judge sameness per segment + fill missing fields + rule on contradictions; materials judged unrelated are dropped (recorded in rec.dropped)."""
        new, offers, gaps, conflicts, rec = s["new"], s["offers"], s["gaps"], s["conflicts"], s["rec"]
        d2, n2 = self.agent(X.fill_prompt(offers, gaps, new, self.today, conflicts),
                            lambda d: X.check_fills(d, offers, gaps, new, self.today, conflicts=conflicts), X.FILL_KEYS)
        d2 = X.clean_json(d2) if d2 is not None else None
        rec = {**rec, "fill_note": n2, "materials": rec["materials"] + [{"n": m["n"], "url": m["url"], "label": m["label"][:200]} for m in new]}
        if d2 is None:
            return {"rec": rec, "verdict": "unfilled"}
        why = {x["n"]: X._ls(" ".join(str(x.get("why") or "").split())).encode("utf-8", "ignore").decode("utf-8")[:60] for x in d2["judged"]}   # lone surrogates would break the UTF-8 encoding on store
        rec["dropped"] = [{"n": x["n"], "url": next(m["url"] for m in new if m["n"] == x["n"]), "why": why[x["n"]]}
                          for x in d2["judged"] if not x["same"]]
        by_n = {m["n"]: m for m in s["mats"]}
        nb = {m["n"]: m for m in new}
        out = X.apply_fills(offers, [{**f, "value": X._ls(f["value"])} for f in d2["fills"]])
        out, done = X.apply_verdicts(out, conflicts, [{**v, "value": X._ls(v["value"])} for v in d2.get("verdicts") or []])
        rec["fills"] = len(d2["fills"])
        return {"rec": rec, "offers": [X.order_src(o, {**by_n, **nb}) for o in out], "verdict": "filled",
                "gaps": {**gaps}, "conflicts": [{**c, "done": i in done} for i, c in enumerate(conflicts)]}

    def settle(self, s: State) -> State:
        """Close: clear fields of unresolved contradictions + write the point; record doubtful terms into caveats."""
        rec = dict(s["rec"])
        cs = [{k: v for k, v in c.items() if k != "done"} for c in s.get("conflicts") or []]
        done = {i for i, c in enumerate(s.get("conflicts") or []) if c.get("done")}
        rec["offers"], rec["conflicts"] = X.settle_conflicts(s.get("offers") or [], cs, done, rec.get("doubts") or [])
        return {"rec": rec}

    # ---------------- routing (one test per edge: tests/test_deals_extractflow.py)
    @staticmethod
    def after_extract(s: State) -> str:
        return s.get("verdict") if s.get("verdict") in ("failed", "none", "need") else "ready"

    @staticmethod
    def after_search(s: State) -> str:
        return "found" if s.get("verdict") == "found" else "nothing"

    def build(self):
        nodes = {n: getattr(self, n) for n in ("preread", "extract", "search", "fill", "settle")}
        return FG.build(State, nodes, entry="preread", name="deals-extract",
                        edges=[("preread", "extract"), ("fill", "settle"), ("settle", FG.END)],
                        branches={"extract": (self.after_extract, {"failed": FG.END, "none": FG.END, "need": "search", "ready": "settle"}),
                                  "search": (self.after_search, {"found": "fill", "nothing": "settle"})})


def run(mats: list[dict], *, agent, cat, known, today: date, enrich=None, log=print, read_article=None, registry=None, links=None, note_jargon=True, known_fn=None) -> dict:
    """-> rec (same shape as before + reads / queries / dropped / conflicts / doubts / unread_images). registry defaults to config/deals_extsearch.toml;
    unreadable = treated as not registered (fill with the old single query; ⛔ a broken registry must not break extraction)."""
    reg = registry
    if reg is None:
        try:
            reg = E.load()
        except E.ExConfigError as e:
            log(f"source registry unreadable, treated as not registered: {e}")
    app = Flow(agent=agent, cat=cat, known=known, today=today, enrich=enrich, read_article=read_article, registry=reg, log=log, links=links, note_jargon=note_jargon, known_fn=known_fn).build()
    final = app.invoke({"mats": mats})
    return final["rec"]
