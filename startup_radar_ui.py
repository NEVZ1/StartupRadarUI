#!/usr/bin/env python3
"""
startup_radar_ui.py — Startup Radar with a real desktop UI (Tkinter)

Outputs (same as before):
  - out/ranked.csv
  - out/brand_patterns.md
  - out/feature_matrix.csv
"""

import argparse, csv, math, os, re, sys, threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple, Optional

import requests
import tkinter as tk
from tkinter import ttk, messagebox

# -----------------------------
# Core logic (no pandas)
# -----------------------------
def lognorm(x: float) -> float:
    try:
        return math.log1p(max(float(x or 0), 0.0))
    except Exception:
        return 0.0

def recency_score(updated_iso: str, half_life_days=180) -> float:
    if not updated_iso:
        return 0.0
    try:
        dt = datetime.fromisoformat(updated_iso.replace("Z", "+00:00"))
    except Exception:
        return 0.0
    days = (datetime.now(timezone.utc) - dt).days
    return math.exp(-math.log(2) * (days / half_life_days))

def contains_keywords(text: str, keywords: List[str]) -> float:
    text = (text or "").lower()
    hits = sum(1 for k in keywords if k.lower() in text)
    return hits / max(len(keywords), 1)

def safe_float(x):
    try:
        return float(x)
    except Exception:
        return None

def quantile(values: List[float], q: float) -> float:
    xs = sorted(v for v in values if isinstance(v, (int, float)))
    if not xs:
        return 0.0
    idx = (len(xs) - 1) * q
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return xs[lo]
    return xs[lo] + (xs[hi] - xs[lo]) * (idx - lo)

def normalize(values: List[float]) -> List[float]:
    lo = quantile(values, 0.05)
    hi = quantile(values, 0.95)
    out = []
    rng = hi - lo
    for v in values:
        v = 0.0 if v is None or not isinstance(v, (int, float)) else v
        if rng <= 0:
            out.append(0.0)
        else:
            out.append(max(0.0, min(1.0, (min(max(v, lo), hi) - lo) / rng)))
    return out

def fetch_itunes_apps(keywords: List[str], country="us", limit=50) -> List[Dict[str, Any]]:
    q = " ".join(keywords)
    url = "https://itunes.apple.com/search"
    params = {"term": q, "entity": "software", "country": country, "limit": limit}
    r = requests.get(url, params=params, timeout=20)
    r.raise_for_status()

    out = []
    for it in r.json().get("results", []):
        out.append({
            "source": "appstore",
            "entity_type": "app",
            "name": it.get("trackName"),
            "entity_url": it.get("trackViewUrl"),
            "description": it.get("description"),
            "rating": safe_float(it.get("averageUserRating") or it.get("averageUserRatingForCurrentVersion")),
            "ratings_count": safe_float(it.get("userRatingCount") or it.get("userRatingCountForCurrentVersion")),
            "price": it.get("price"),
            "seller": it.get("sellerName"),
            "genre": it.get("primaryGenreName"),
            "stars": None,
            "forks": None,
            "updated_at": None,
            "language": None,
        })
    return out

def fetch_github_repos(keywords: List[str], per_page=30, gh_token=None) -> List[Dict[str, Any]]:
    q = "+".join([re.sub(r"\s+", "+", k.strip()) for k in keywords if k.strip()])
    url = "https://api.github.com/search/repositories"
    params = {"q": q + "+in:name,description,readme", "sort": "stars", "order": "desc", "per_page": per_page}
    headers = {"Accept": "application/vnd.github+json"}
    if gh_token:
        headers["Authorization"] = f"Bearer {gh_token}"

    r = requests.get(url, params=params, headers=headers, timeout=20)
    r.raise_for_status()

    out = []
    for it in r.json().get("items", []):
        out.append({
            "source": "github",
            "entity_type": "repo",
            "name": it.get("full_name"),
            "entity_url": it.get("html_url"),
            "description": it.get("description"),
            "rating": None,
            "ratings_count": None,
            "price": None,
            "seller": None,
            "genre": None,
            "stars": safe_float(it.get("stargazers_count")),
            "forks": safe_float(it.get("forks_count")),
            "updated_at": it.get("pushed_at") or it.get("updated_at"),
            "language": it.get("language"),
        })
    return out

def score_records(recs: List[Dict[str, Any]], keywords: List[str]) -> List[Dict[str, Any]]:
    pop_raw, qual_raw, mom_raw, rel_raw = [], [], [], []

    for r in recs:
        if r["entity_type"] == "app":
            pop = safe_float(r.get("ratings_count")) or 0.0
            qual = safe_float(r.get("rating")) or 0.0
            mom = 0.0
        else:
            pop = safe_float(r.get("stars")) or 0.0
            forks = max(safe_float(r.get("forks")) or 1.0, 1.0)
            qual = min(5.0, (safe_float(r.get("stars")) or 0.0) / forks)
            mom = recency_score(r.get("updated_at") or "")

        rel = contains_keywords((r.get("name") or "") + " " + (r.get("description") or ""), keywords)

        r["_pop_raw"] = lognorm(pop)
        r["_qual_raw"] = qual
        r["_mom_raw"] = mom
        r["_rel_raw"] = rel

        pop_raw.append(r["_pop_raw"])
        qual_raw.append(r["_qual_raw"])
        mom_raw.append(r["_mom_raw"])
        rel_raw.append(r["_rel_raw"])

    pop_n = normalize(pop_raw)
    qual_n = normalize(qual_raw)
    mom_n = normalize(mom_raw)
    rel_n = normalize(rel_raw)

    for i, r in enumerate(recs):
        r["popularity_norm"] = pop_n[i]
        r["quality_norm"] = qual_n[i]
        r["momentum_norm"] = mom_n[i]
        r["relevance_norm"] = rel_n[i]
        r["success_score"] = (
            0.40 * r["popularity_norm"] +
            0.30 * r["quality_norm"] +
            0.20 * r["momentum_norm"] +
            0.10 * r["relevance_norm"]
        )

    recs.sort(key=lambda x: x["success_score"], reverse=True)
    return recs

def top_ngrams(names: List[str], n=2, topk=20) -> List[str]:
    from collections import Counter
    toks = []
    for name in names:
        words = re.findall(r"[A-Za-z0-9]+", (name or "").lower())
        for i in range(len(words) - n + 1):
            toks.append(tuple(words[i:i+n]))
    c = Counter(toks)
    return [" ".join(k) for k, _ in c.most_common(topk)]

def extract_feature_flags(texts: List[str], vocab=None) -> Tuple[List[str], List[List[int]]]:
    vocab = vocab or [
        "ai","assistant","sync","calendar","export","teams","api","automation","privacy","offline",
        "cloud","widgets","dashboard","analytics","chat","note","habit","reminder","billing",
        "subscription","multi-language","ocr","voice","pdf","image","video"
    ]
    rows = []
    for t in texts:
        low = (t or "").lower()
        rows.append([1 if k in low else 0 for k in vocab])
    return vocab, rows

def write_ranked_csv(path: Path, recs: List[Dict[str, Any]]) -> None:
    cols = [
        "entity_type","name","entity_url","description","success_score",
        "popularity_norm","quality_norm","momentum_norm","relevance_norm",
        "ratings_count","rating","stars","forks","updated_at","genre","language","price","seller"
    ]
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(cols)
        for r in recs:
            w.writerow([r.get(c, "") if r.get(c, "") is not None else "" for c in cols])

def write_patterns_md(path: Path, names: List[str]) -> None:
    bigrams = top_ngrams(names, 2, 20)
    trigrams = top_ngrams(names, 3, 20)
    with path.open("w", encoding="utf-8") as f:
        f.write("# Brand patterns (name n-grams)\n\n")
        f.write("## Common bigrams\n")
        for b in bigrams:
            f.write(f"- {b}\n")
        f.write("\n## Common trigrams\n")
        for t in trigrams:
            f.write(f"- {t}\n")

def write_feature_matrix_csv(path: Path, recs: List[Dict[str, Any]]) -> None:
    vocab, rows = extract_feature_flags([r.get("description", "") for r in recs])
    hdr = ["entity_type","name","entity_url","success_score"] + vocab
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(hdr)
        for i, r in enumerate(recs):
            w.writerow([
                r.get("entity_type",""),
                r.get("name",""),
                r.get("entity_url",""),
                f'{r.get("success_score", 0):.6f}'
            ] + rows[i])

def parse_keywords(raw: str) -> List[str]:
    """
    Accept:
      habit tracker productivity
      habit tracker, productivity
      "habit tracker" productivity
    """
    raw = (raw or "").strip()
    if not raw:
        return []
    # If user uses quotes, respect them.
    # Basic approach: split by spaces unless quoted, and also allow commas.
    raw = raw.replace(",", " ")
    tokens = re.findall(r'"([^"]+)"|(\S+)', raw)
    out = []
    for a, b in tokens:
        out.append(a or b)
    return [x.strip() for x in out if x.strip()]

def run_radar(keywords: List[str], country: str, limit: int, gh_token: Optional[str], logger) -> Path:
    outdir = Path("out")
    outdir.mkdir(exist_ok=True)

    logger(f"→ Keywords: {keywords}")
    logger(f"→ Country: {country} | Limit: {limit}")

    logger("→ Collecting App Store…")
    apps = fetch_itunes_apps(keywords, country=country, limit=limit)
    logger(f"  Found apps: {len(apps)}")

    logger("→ Collecting GitHub…")
    repos = fetch_github_repos(keywords, per_page=30, gh_token=gh_token)
    logger(f"  Found repos: {len(repos)}")

    recs = score_records(apps + repos, keywords)
    if not recs:
        raise RuntimeError("No results. Try broader keywords.")

    write_ranked_csv(outdir / "ranked.csv", recs)
    write_patterns_md(outdir / "brand_patterns.md", [r.get("name","") for r in recs])
    write_feature_matrix_csv(outdir / "feature_matrix.csv", recs)

    logger("\n✅ Done. See ./out/")
    return outdir

# -----------------------------
# UI
# -----------------------------
class StartupRadarUI(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Startup Radar")
        self.geometry("900x600")

        # Inputs frame
        frm = ttk.Frame(self, padding=10)
        frm.pack(fill="x")

        ttk.Label(frm, text="Keywords (use quotes for phrases):").grid(row=0, column=0, sticky="w")
        self.kw_var = tk.StringVar(value='"habit tracker" productivity')
        self.kw_entry = ttk.Entry(frm, textvariable=self.kw_var, width=70)
        self.kw_entry.grid(row=1, column=0, columnspan=4, sticky="we", pady=(4, 10))

        ttk.Label(frm, text="Country:").grid(row=2, column=0, sticky="w")
        self.country_var = tk.StringVar(value="us")
        ttk.Entry(frm, textvariable=self.country_var, width=8).grid(row=2, column=1, sticky="w", padx=(6, 16))

        ttk.Label(frm, text="App limit:").grid(row=2, column=2, sticky="e")
        self.limit_var = tk.StringVar(value="50")
        ttk.Entry(frm, textvariable=self.limit_var, width=8).grid(row=2, column=3, sticky="w", padx=(6, 0))

        ttk.Label(frm, text="GitHub token (optional):").grid(row=3, column=0, sticky="w", pady=(10, 0))
        self.token_var = tk.StringVar(value=os.getenv("GITHUB_TOKEN", ""))
        self.token_entry = ttk.Entry(frm, textvariable=self.token_var, width=70, show="•")
        self.token_entry.grid(row=4, column=0, columnspan=4, sticky="we", pady=(4, 10))

        frm.columnconfigure(0, weight=1)

        # Buttons
        btns = ttk.Frame(self, padding=(10, 0))
        btns.pack(fill="x")

        self.run_btn = ttk.Button(btns, text="Run Radar", command=self.on_run)
        self.run_btn.pack(side="left")

        self.open_btn = ttk.Button(btns, text="Open ./out", command=self.open_out, state="disabled")
        self.open_btn.pack(side="left", padx=8)

        self.clear_btn = ttk.Button(btns, text="Clear Log", command=self.clear_log)
        self.clear_btn.pack(side="left", padx=8)

        # Log output
        logfrm = ttk.Frame(self, padding=10)
        logfrm.pack(fill="both", expand=True)

        self.log = tk.Text(logfrm, wrap="word")
        self.log.pack(fill="both", expand=True)

        self.out_dir: Optional[Path] = None

    def log_line(self, msg: str):
        self.log.insert("end", msg + "\n")
        self.log.see("end")
        self.update_idletasks()

    def clear_log(self):
        self.log.delete("1.0", "end")

    def open_out(self):
        if not self.out_dir:
            return
        try:
            os.startfile(str(self.out_dir.resolve()))
        except Exception as e:
            messagebox.showerror("Open folder failed", str(e))

    def on_run(self):
        keywords = parse_keywords(self.kw_var.get())
        if not keywords:
            messagebox.showerror("Missing keywords", "Type at least 1 keyword.")
            return

        country = (self.country_var.get() or "us").strip().lower()
        try:
            limit = int(self.limit_var.get().strip())
        except Exception:
            messagebox.showerror("Bad limit", "Limit must be a number (e.g., 50).")
            return

        gh_token = (self.token_var.get() or "").strip() or None

        self.run_btn.config(state="disabled")
        self.open_btn.config(state="disabled")
        self.log_line("========================================")
        self.log_line("Starting…")

        def worker():
            try:
                out = run_radar(keywords, country, limit, gh_token, logger=self.log_line)
                self.out_dir = out
                self.open_btn.config(state="normal")
                messagebox.showinfo("Done", f"Saved results to: {out.resolve()}")
            except Exception as e:
                self.log_line(f"\n❌ Error: {e}")
                messagebox.showerror("Run failed", str(e))
            finally:
                self.run_btn.config(state="normal")

        threading.Thread(target=worker, daemon=True).start()

def cli_main():
    ap = argparse.ArgumentParser(description="Startup Radar (CLI)")
    ap.add_argument("--kw", nargs="+", required=True, help="Keywords (use quotes for phrases)")
    ap.add_argument("--country", default="us")
    ap.add_argument("--limit", type=int, default=50)
    args = ap.parse_args()

    def logger(s): print(s)

    outdir = run_radar(args.kw, args.country, args.limit, os.getenv("GITHUB_TOKEN"), logger=logger)
    print("✅ Saved to:", outdir.resolve())

if __name__ == "__main__":
    # If launched without args, open UI. If args provided, run CLI.
    if len(sys.argv) == 1:
        app = StartupRadarUI()
        app.mainloop()
    else:
        cli_main()
