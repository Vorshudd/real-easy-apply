"""
Real Easy Apply - semi-automatic LinkedIn Easy Apply job applications with a settings window.

Install:
    pip install -r requirements.txt
    playwright install chromium
Run:
    python real_easy_apply.py

- Settings, answers, the browser profile (your LinkedIn sign-in) and the log are
  stored per user, outside this folder (see "Data folder" in the Log tab).
- Fields LinkedIn has already pre-filled are left untouched - only empty fields are filled.
- Unknown question -> dialog: pick/type an answer, optionally save it.
- Form error -> pause: fix it in the browser and click "Yes".

NOTE: automation violates the LinkedIn User Agreement - use at your own risk, keep limits low.
"""

import csv
import json
import os
import shutil
import subprocess
import sys
import queue
import random
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode

import tkinter as tk
from tkinter import ttk, messagebox

from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

def data_dir():
    """Per-user data folder (NOT the script folder), so the script can be shared as a single file.
    Windows: %LOCALAPPDATA%\\RealEasyApply, macOS: ~/Library/Application Support/RealEasyApply,
    Linux: ~/.local/share/RealEasyApply. Override with the REAL_EASY_APPLY_HOME environment variable."""
    if os.environ.get("REAL_EASY_APPLY_HOME"):
        return Path(os.environ["REAL_EASY_APPLY_HOME"]).expanduser()
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return base / "RealEasyApply"


BASE_DIR = data_dir()
BASE_DIR.mkdir(parents=True, exist_ok=True)
CONFIG_FILE = BASE_DIR / "li_config.json"
LOG_FILE = BASE_DIR / "applied_jobs.csv"
PROFILE_DIR = BASE_DIR / "li_profile"
DEBUG_DIR = BASE_DIR / "li_debug"

# Collects job IDs from the search page regardless of the exact markup
COLLECT_IDS_JS = r"""
() => {
  const ids = [];
  const add = v => { if (v && /^\d+$/.test(v) && !ids.includes(v)) ids.push(v); };
  document.querySelectorAll('[data-occludable-job-id]').forEach(e => add(e.getAttribute('data-occludable-job-id')));
  document.querySelectorAll('[data-job-id]').forEach(e => add(e.getAttribute('data-job-id')));
  document.querySelectorAll('a[href]').forEach(a => {
    const m = a.href.match(/\/jobs\/view\/(\d+)|currentJobId=(\d+)/);
    if (m) add(m[1] || m[2]);
  });
  return ids;
}
"""

# Job cards in the search list (new LinkedIn UI): id + visible text
CARD_SEL = "[role='button'][componentkey^='job-card-component-ref-']"
CARDS_JS = r"""
() => Array.from(document.querySelectorAll("[role='button'][componentkey^='job-card-component-ref-']"))
  .map(c => ({id: c.getAttribute('componentkey').replace('job-card-component-ref-', ''), text: c.innerText}))
"""
# "Easy Apply" button in the job details pane (real <button>, not the job card)
EASY_APPLY_BTN = "button[aria-label^='Easy Apply']:visible"

# Job IDs embedded anywhere in the page HTML (new LinkedIn UI has no plain job links)
JOB_ID_PATTERNS = re.compile(r"jobPosting(?::|%3A)(\d{8,})|currentJobId=(\d{8,})|/jobs/view/(\d{8,})")
# Buttons of the Easy Apply flow
FLOW_BTN = re.compile(r"^\s*(Next|Review|Submit application)\b|Continue to next step", re.I)

# Question text for a form field, independent of markup
QUESTION_JS = r"""
(el) => {
  const clean = t => (t || '').split('\n').map(s => s.trim())
    .filter(s => s && !/^\d+\/\d+$/.test(s) && !/^(this field is required|please (enter|select|make|provide)\b)/i.test(s));
  const root = el.getRootNode();
  if (el.id) {
    const l = root.querySelector(`label[for="${CSS.escape(el.id)}"]`);
    if (l && clean(l.innerText).length) return clean(l.innerText)[0];
  }
  const lb = el.getAttribute('aria-labelledby');
  if (lb) {
    const t = lb.split(' ').map(id => (root.getElementById(id) || {}).innerText || '').join('\n');
    if (clean(t).length) return clean(t)[0];
  }
  const wrap = el.closest('label');
  if (wrap && clean(wrap.innerText).length) return clean(wrap.innerText)[0];
  if (el.getAttribute('aria-label')) return el.getAttribute('aria-label');
  let a = el.parentElement;
  for (let i = 0; a && i < 6; i++, a = a.parentElement) {
    const ls = clean(a.innerText);
    if (ls.length) return ls[0];
  }
  return el.getAttribute('placeholder') || '';
}
"""

# Radio / checkbox groups inside the dialog: question, options, required, multi, suspicious
GROUPS_JS = r"""
(root, type) => {
  const ERR = /^(this field is required|please (enter|select|make|provide)\b|.*\bis required\.?$)/i;
  const clean = t => (t || '').split('\n').map(s => s.trim()).filter(Boolean);
  const textOf = el => clean(el && el.innerText).filter(l => !ERR.test(l));
  const sel = `input[type="${type}"]`;
  const OTHER = 'input:not([type=checkbox]):not([type=radio]):not([type=hidden]), select, textarea, ' +
                (type === 'checkbox' ? 'input[type=radio]' : 'input[type=checkbox]');
  const labelCache = new Map();
  const labelOf = inp => {
    if (labelCache.has(inp)) return labelCache.get(inp);
    const r = inp.getRootNode();
    let res = '';
    const l = inp.id && r.querySelector(`label[for="${CSS.escape(inp.id)}"]`);
    const w = inp.closest('label');
    const lb = inp.getAttribute('aria-labelledby');
    if (l && textOf(l).length) res = textOf(l)[0];
    else if (w && textOf(w).length) res = textOf(w)[0];
    else if (lb) res = clean(lb.split(' ').map(id => (r.getElementById(id) || {}).innerText || '').join('\n'))[0] || '';
    if (!res) {  // smallest ancestor with text that contains no other input of this type
      let a = inp.parentElement;
      for (let k = 0; a && k < 5 && !res; k++, a = a.parentElement) {
        if (a.querySelectorAll(sel).length > 1) break;
        res = textOf(a)[0] || '';
      }
    }
    res = res || inp.getAttribute('aria-label') || '';
    labelCache.set(inp, res);
    return res;
  };
  // Question block of an input: the first ancestor that has text other than option labels.
  // Stops before a block that also holds other kinds of fields (that would be the whole form).
  const containerOf = inp => {
    let a = inp.parentElement, last = inp.parentElement;
    for (let k = 0; a && k < 12; k++, a = a.parentElement) {
      if (a.querySelector(OTHER)) return last;
      const labs = new Set(Array.from(a.querySelectorAll(sel)).map(labelOf));
      if (textOf(a).some(l => !labs.has(l))) return a;
      last = a;
      if (a === root) break;
    }
    return last;
  };
  const inputs = Array.from(root.querySelectorAll(sel));
  const allLabels = new Set(inputs.map(labelOf));
  const groups = new Map();
  inputs.forEach((inp, i) => {
    const fs = inp.closest('fieldset,[role=radiogroup],[role=group]');
    const key = (type === 'radio' && inp.name) ? 'n:' + inp.name : (fs || containerOf(inp));
    if (!groups.has(key)) groups.set(key, {container: typeof key === 'string' ? null : key, opts: []});
    groups.get(key).opts.push({i, inp, label: labelOf(inp), checked: inp.checked});
  });
  const out = [];
  for (const {container, opts} of groups.values()) {
    const first = opts[0].inp;
    const labels = new Set(opts.map(o => o.label));
    let box = first.parentElement;
    while (box && !opts.every(o => box.contains(o.inp))) box = box.parentElement;
    let question = '';
    const fs = first.closest('fieldset');
    const legend = fs && fs.querySelector('legend');
    if (legend) question = textOf(legend)[0] || '';
    const grp = first.closest('[role=radiogroup],[role=group]');
    if (!question && grp && grp.getAttribute('aria-labelledby')) {
      const r = first.getRootNode();
      question = clean(grp.getAttribute('aria-labelledby').split(' ')
                 .map(id => (r.getElementById(id) || {}).innerText || '').join('\n'))[0] || '';
    }
    if (!question && grp && grp.getAttribute('aria-label')) question = grp.getAttribute('aria-label');
    for (const el of [container, box]) {
      if (!question && el) question = textOf(el).filter(l => !labels.has(l))[0] || '';
    }
    // a lone checkbox with nothing but its own label ("I agree to ... *")
    if (!question && opts.length === 1 && type === 'checkbox') question = opts[0].label;
    // otherwise: nearest text ABOVE the group
    let child = container || box || first, a = child.parentElement;
    for (let k = 0; !question && a && k < 6; k++, child = a, a = a.parentElement) {
      for (let prev = child.previousElementSibling; prev && !question; prev = prev.previousElementSibling) {
        const ls = textOf(prev).filter(l => !labels.has(l));
        if (ls.length) question = ls[ls.length - 1];
      }
    }
    const near = clean(((container || box || first).parentElement || {}).innerText)
                 .concat(clean((container || {}).innerText));
    const required = opts.some(o => o.inp.required || o.inp.getAttribute('aria-required') === 'true')
                     || /\*\s*$/.test(question) || near.some(l => ERR.test(l));
    // question text equal to an option of ANOTHER group = the form was not understood
    const suspicious = !question || (allLabels.has(question) && !labels.has(question));
    out.push({question, required, suspicious, multi: type === 'checkbox' && opts.length > 1,
              checked: opts.some(o => o.checked),
              options: opts.map(o => ({i: o.i, label: o.label, checked: o.checked}))});
  }
  return out;
}
"""

# Scrolls every scrollable container a bit (the job list loads lazily)
SCROLL_JS = r"""
() => {
  for (const el of document.querySelectorAll('*')) {
    const st = getComputedStyle(el);
    if (el.scrollHeight > el.clientHeight + 50 && /(auto|scroll)/.test(st.overflowY)) el.scrollTop += 700;
  }
  window.scrollBy(0, 700);
}
"""

# Same labels as LinkedIn's search filters -> URL codes
DATE_POSTED = {"Any time": "", "Past 24 hours": "r86400", "Past week": "r604800", "Past month": "r2592000"}
WORK_TYPE = {"Any": "", "On-site": "1", "Remote": "2", "Hybrid": "3"}

# Multiplier for all "human-like" pauses. Functional waits (page loading) are not scaled.
SPEED = {"Safe": 1.0, "Normal": 0.5, "Fast": 0.2}

# Visible, enabled, EMPTY fields (one round-trip instead of several per field)
EMPTY_FIELDS_JS = r"""
(root, sel) => Array.from(root.querySelectorAll(sel)).map((e, i) => {
  const visible = e.getClientRects().length > 0 && getComputedStyle(e).visibility !== 'hidden';
  return (visible && !e.disabled && !e.readOnly && !(e.value || '').trim()) ? i : -1;
}).filter(i => i >= 0)
"""

# Jobs with these statuses in the log are never opened again
FINAL_STATUSES = {"applied", "already_applied", "skipped_blacklist", "skipped_not_easy_apply"}
# Whole line: "Applied", "Applied 3 days ago", "Applied on 12/01" (but not "Applied Scientist")
APPLIED_MARKER = re.compile(r"Applied(\s+\d+\s+\w+\s+ago|\s+on\s.+)?", re.I)

DEFAULT_CONFIG = {
    "searches": [["QA Engineer", "United Kingdom"]],
    "date_posted": "Past week",
    "work_type": "Any",
    "max_applications": 15,
    "max_pages": 4,
    "confirm_before_submit": True,
    "dry_run": False,
    "unfollow_company": True,
    "retry_skipped": True,
    "skip_optional": True,
    "speed": "Normal",
    "ask_choices": True,
    "phone": "",
    "title_blacklist": ["senior manager", "head of", "director", "intern", "principal"],
    "company_blacklist": [],
    # Generic starter answers - edit them on the Answers tab (they are saved per user, not in this file)
    "answers": {
        "years of experience": "3",
        "how many years": "3",
        "notice period": "1 month",
    },
}


def migrate_old_files():
    """Copies files from older versions (script folder / start folder) into the data folder once."""
    copied = []
    for old in {Path(__file__).resolve().parent, Path.cwd()}:
        if old == BASE_DIR:
            continue
        for name in ("li_config.json", "applied_jobs.csv", "li_profile"):
            src, dst = old / name, BASE_DIR / name
            if src.exists() and not dst.exists():
                try:
                    if src.is_dir():
                        shutil.copytree(src, dst)
                    else:
                        shutil.copy2(src, dst)
                    copied.append(str(src))
                except OSError:
                    pass
    return copied


def open_folder(path):
    if sys.platform == "win32":
        os.startfile(path)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if CONFIG_FILE.exists():
        cfg.update(json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
    # values from older config versions
    if cfg["date_posted"] not in DATE_POSTED:
        cfg["date_posted"] = DEFAULT_CONFIG["date_posted"]
    if cfg.get("speed") not in SPEED:
        cfg["speed"] = DEFAULT_CONFIG["speed"]
    if cfg["work_type"] not in WORK_TYPE:
        cfg["work_type"] = DEFAULT_CONFIG["work_type"]
    return cfg


def save_config(cfg):
    """Writes via a temp file, so a crash never leaves a half-written config. Returns error text or None."""
    tmp = CONFIG_FILE.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(CONFIG_FILE)
        return None
    except OSError as e:
        return f"Could not save {CONFIG_FILE}: {e}"


def norm(text):
    return re.sub(r"\s+", " ", text or "").strip(" *").lower()


def clean_label(text):
    """LinkedIn often duplicates question text (visible + hidden span)."""
    line = next((l.strip() for l in (text or "").splitlines() if l.strip()), "")
    n = len(line)
    if n and n % 2 == 0 and line[: n // 2] == line[n // 2:]:
        line = line[: n // 2]
    return line


def match_option(ans, options):
    a = norm(ans)
    for o in options:
        if norm(o) == a:
            return o
    for o in options:
        if norm(o).startswith(a):
            return o
    for o in options:
        if a in norm(o):
            return o
    return None


class Stopped(Exception):
    pass


class SkipJob(Exception):
    pass


# ============================ AUTOMATION ============================

class Bot:
    def __init__(self, cfg, uiq, stop_event):
        self.cfg = cfg
        self.uiq = uiq
        self.stop = stop_event
        self.page = None
        self.force_required = False  # True after the form showed "required" errors
        self.manual_done = set()     # questions already handed to the user in this application

    # --- talking to the window ---
    def log(self, msg):
        self.uiq.put(("log", msg))

    def ask(self, kind, payload):
        reply = queue.Queue()
        self.uiq.put(("ask", kind, payload, reply))
        while True:
            if self.stop.is_set():
                raise Stopped
            try:
                return reply.get(timeout=0.3)
            except queue.Empty:
                pass

    def pause(self, a=1.5, b=4.0, fixed=False):
        k = 1.0 if fixed else SPEED.get(self.cfg.get("speed"), 0.5)
        ms = max(100, int(random.uniform(a, b) * k * 1000))
        while ms > 0:
            if self.stop.is_set():
                raise Stopped
            step = min(500, ms)
            self.page.wait_for_timeout(step)
            ms -= step

    # --- answers ---
    def match(self, question):
        """(key, answer) of the longest saved key contained in the question, or (None, None)."""
        q = norm(question)
        for key, val in sorted(self.cfg["answers"].items(), key=lambda kv: -len(kv[0])):
            if key and norm(key) in q:
                return key, val
        return None, None

    def answer_for(self, question):
        return self.match(question)[1]

    def choose_many(self, job, q, names, required):
        """Several options for a checkbox question. Saved answer format: 'A; B; C'."""
        key, ans = self.match(q)
        saved = [match_option(a.strip(), names) for a in (ans or "").split(";") if a.strip()]
        saved = [x for x in saved if x]
        if saved and not self.cfg.get("ask_choices", True):
            return saved
        if not saved and self.skip_optional(required, q):
            return []
        res = self.ask("question", {"job": job, "question": q, "options": names, "multi": True,
                                    "suggested": saved, "key": key})
        if res is None:
            raise SkipJob
        picked = [match_option(x.strip(), names) for x in res.split(";") if x.strip()]
        return [x for x in picked if x]

    def choose(self, job, q, names, required):
        """Picks an option for a radio/dropdown question. Returns the option text or None (= leave empty)."""
        key, ans = self.match(q)
        suggested = match_option(ans, names) if ans else None
        if suggested and not self.cfg.get("ask_choices", True):
            return suggested                      # auto mode: use the saved answer
        if not suggested and self.skip_optional(required, q):
            return None                           # optional, nothing saved -> leave empty
        a = self.ask_unknown(job, q, names, suggested=suggested, key=key)
        return match_option(a, names) if a else None

    def ask_unknown(self, job, question, options=None, suggested=None, key=None):
        """Returns the answer, "" = leave the field empty, raises SkipJob = skip the job."""
        res = self.ask("question", {"job": job, "question": question, "options": options,
                                    "suggested": suggested, "key": key})
        if res is None:
            raise SkipJob
        return res

    @staticmethod
    def is_required(el, question):
        try:
            if el.evaluate("e => e.required || e.getAttribute('aria-required') === 'true'"):
                return True
        except Exception:
            pass
        return question.rstrip().endswith("*")

    def skip_optional(self, required, q):
        """Optional question without a saved answer -> leave empty (if enabled)."""
        if not required and not self.force_required and self.cfg.get("skip_optional", True):
            self.log(f"   optional, left empty: {q}")
            return True
        return False

    # --- form ---
    def label_for(self, modal, el):
        try:
            return clean_label(el.evaluate(QUESTION_JS))
        except Exception:
            return ""

    def click_choice(self, modal, input_type, index):
        inp = modal.locator(f"input[type='{input_type}']").nth(index)
        try:
            inp.check(timeout=3000)
        except Exception:
            inp.evaluate("""e => {
                const l = e.id && e.getRootNode().querySelector(`label[for="${CSS.escape(e.id)}"]`);
                (l || e.closest('label') || e).click();
            }""")

    def fill_step(self, modal, job):
        # Text fields
        sel = ("input[type='text'], input[type='tel'], input[type='number'], "
               "input[type='email'], input:not([type]), textarea")
        fields = modal.locator(sel)
        for i in modal.evaluate(EMPTY_FIELDS_JS, sel):  # pre-filled fields are not in this list
            el = fields.nth(i)
            q = self.label_for(modal, el)
            ident = ((el.get_attribute("id") or "") + (el.get_attribute("name") or "")).lower()
            if self.cfg["phone"] and ("phone" in ident or "phone" in q.lower() or "mobile" in q.lower()):
                ans = self.cfg["phone"]
            else:
                ans = self.answer_for(q)
            if ans is None:
                if self.skip_optional(self.is_required(el, q), q):
                    continue
                ans = self.ask_unknown(job, q or "(question without a label)")
                if ans == "":
                    continue
            el.fill(str(ans))
            if el.get_attribute("role") == "combobox" or el.get_attribute("aria-autocomplete"):
                self.pause(1, 1.5, fixed=True)  # autocomplete (city etc.)
                el.press("ArrowDown")
                el.press("Enter")
            self.pause(0.3, 0.8)

        # Dropdowns
        selects = modal.locator("select")
        todo = modal.evaluate("""r => Array.from(r.querySelectorAll('select')).map((e, i) =>
            (e.getClientRects().length && (e.selectedIndex <= 0 ||
             /select an option/i.test(e.options[e.selectedIndex].text))) ? i : -1).filter(i => i >= 0)""")
        for si in todo:
            s = selects.nth(si)
            opts = s.evaluate("e => Array.from(e.options).map(o => ({v: o.value, t: o.text.trim()}))")
            idx = s.evaluate("e => e.selectedIndex")
            if idx > 0 and "select an option" not in opts[idx]["t"].lower():
                continue  # already selected
            texts = [o["t"] for o in opts if o["t"] and "select an option" not in o["t"].lower()]
            q = self.label_for(modal, s)
            choice = self.choose(job, q, texts, self.is_required(s, q))
            if choice is None:
                continue
            value = next(o["v"] for o in opts if o["t"] == choice)
            s.select_option(value=value)
            self.pause(0.3, 0.8)

        # Radio buttons and checkboxes (single choice, multi choice, consent boxes)
        for input_type in ("radio", "checkbox"):
            for g in modal.evaluate(GROUPS_JS, input_type):
                if g["checked"]:
                    continue  # something already selected - keep it
                if input_type == "checkbox" and not g["required"] and not self.force_required:
                    continue  # optional checkbox - leave as is
                q = clean_label(g["question"])
                names = [o["label"] for o in g["options"] if o["label"]]
                if g["suspicious"]:
                    # the question could not be recognised - never guess, let the user do it
                    sig = "|".join(names[:3])
                    if sig not in self.manual_done:
                        self.manual_done.add(sig)
                        if not self.ask("manual", {"job": job, "reason":
                                        "Could not recognise a question with options: "
                                        + ", ".join(names[:5]) + ("..." if len(names) > 5 else "")
                                        + "\nPlease answer it in the browser."}):
                            raise SkipJob
                    continue
                if g["multi"]:
                    chosen = self.choose_many(job, q, names, g["required"])
                else:
                    one = self.choose(job, q, names, g["required"])
                    chosen = [one] if one else []
                for choice in chosen:
                    idx = next(o["i"] for o in g["options"] if o["label"] == choice)
                    self.click_choice(modal, input_type, idx)
                    self.pause(0.2, 0.5)

    ERROR_TEXT = re.compile(r"^\s*(This field is required|Please (enter|select|make|provide)\b|.*\bis required\.?\s*$)", re.I)

    def has_errors(self, modal):
        if modal.locator(".artdeco-inline-feedback--error:visible, [aria-invalid='true']:visible").count():
            return True
        return modal.get_by_text(self.ERROR_TEXT).filter(visible=True).count() > 0

    def discard(self):
        p = self.page
        if not p.locator("button[aria-label='Dismiss']:visible").count():
            return
        try:
            p.locator("button[aria-label='Dismiss']:visible").first.click(timeout=3000)
            p.wait_for_timeout(800)
            p.locator("button[data-control-name='discard_application_confirm_btn'], "
                      "button:has-text('Discard')").first.click(timeout=3000)
        except PWTimeout:
            pass

    def find_modal(self, timeout=15):
        """Visible dialog (role=dialog, <dialog> or aria-modal) with Next/Review/Submit, in any frame."""
        end = time.time() + timeout
        while time.time() < end:
            for fr in self.page.frames:
                try:
                    cand = fr.get_by_role("dialog").or_(fr.locator("[aria-modal='true']")) \
                             .filter(has=fr.get_by_role("button", name=FLOW_BTN))
                    for i in range(cand.count()):
                        if cand.nth(i).is_visible():
                            return cand.nth(i)
                except Exception:
                    pass
            self.pause(0.3, 0.3, fixed=True)
        # diagnostics for the log
        for i, fr in enumerate(self.page.frames):
            try:
                self.log(f"   frame {i}: dialogs={fr.get_by_role('dialog').count()}, "
                         f"aria-modal={fr.locator('[aria-modal=true]').count()}, "
                         f"flow buttons={fr.get_by_role('button', name=FLOW_BTN).count()} ({fr.url[:60]})")
            except Exception:
                pass
        raise PWTimeout("Easy Apply dialog not found")

    def apply_modal(self, job, company):
        p = self.page
        modal = self.find_modal()
        self.force_required = False
        self.manual_done = set()
        stuck = 0

        for _ in range(15):
            self.pause(0.8, 1.5)
            self.fill_step(modal, job)

            if not modal.is_visible():
                modal = self.find_modal()
            submit = modal.get_by_role("button", name=re.compile(r"Submit application", re.I))
            review = modal.get_by_role("button", name=re.compile(r"^\s*Review", re.I))
            nxt = modal.get_by_role("button", name=re.compile(r"^\s*Next\b|Continue to next step", re.I))

            if submit.count():
                if self.cfg["unfollow_company"]:
                    inp = modal.locator("#follow-company-checkbox")
                    if inp.count() and inp.is_checked():
                        modal.locator("label[for='follow-company-checkbox']").click()
                if self.cfg["dry_run"]:
                    return "dry_run"
                if self.cfg["confirm_before_submit"]:
                    if not self.ask("confirm", {"job": job, "company": company}):
                        return "skipped_by_user"
                submit.first.click()
                self.pause(1.5, 2.5, fixed=True)
                try:
                    p.locator("button[aria-label='Dismiss']:visible").first.click(timeout=3000)
                except PWTimeout:
                    pass
                return "applied"

            btn = review if review.count() else nxt
            if not btn.count():
                if not self.ask("manual", {"job": job, "reason": "Next/Review button not found."}):
                    return "skipped_no_button"
                continue
            self.log(f"   -> {btn.first.inner_text().strip() or 'Next'}")
            before = modal.inner_text()
            btn.first.click()
            self.pause(0.6, 1.0, fixed=True)  # let the next step render
            if self.has_errors(modal):
                if not self.force_required:
                    # first time: the form says something is required -> fill every empty field, asking if needed
                    self.log("   form shows 'required' errors - answering all empty fields")
                    self.force_required = True
                    continue
                if not self.ask("manual", {"job": job, "reason": "The form still shows an error."}):
                    return "skipped_form_errors"
                stuck = 0
                continue  # fixed by the user
            self.force_required = False
            if modal.is_visible() and modal.inner_text() == before:
                stuck += 1
                if stuck >= 2:
                    if not self.ask("manual", {"job": job, "reason": "The form does not move to the next step."}):
                        return "skipped_stuck"
                    stuck = 0
            else:
                stuck = 0

        return "skipped_too_many_steps"

    # --- main loop ---
    def write_log(self, job_id, title, company, status, url):
        new = not LOG_FILE.exists()
        with LOG_FILE.open("a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=["time", "job_id", "title", "company", "status", "url"])
            if new:
                w.writeheader()
            w.writerow({"time": datetime.now().isoformat(timespec="seconds"), "job_id": job_id,
                        "title": title, "company": company, "status": status, "url": url})
        self.log(f"[{status}] {title} - {company}")

    def skip_ids(self):
        """job_ids not to open. Uses the latest status of each job."""
        if not LOG_FILE.exists():
            return set()
        last = {}
        with LOG_FILE.open(encoding="utf-8") as f:
            for r in csv.DictReader(f):
                last[r["job_id"]] = r["status"]
        if not self.cfg.get("retry_skipped", True):
            return set(last)
        return {jid for jid, st in last.items() if st in FINAL_STATUSES}

    @staticmethod
    def looks_applied(text):
        return any(APPLIED_MARKER.fullmatch(l.strip()) for l in (text or "").splitlines())

    def search_url(self, keywords, location, start):
        params = {"keywords": keywords, "location": location, "f_AL": "true", "start": start}
        if DATE_POSTED.get(self.cfg["date_posted"]):
            params["f_TPR"] = DATE_POSTED[self.cfg["date_posted"]]
        if WORK_TYPE.get(self.cfg["work_type"]):
            params["f_WT"] = WORK_TYPE[self.cfg["work_type"]]
        return "https://www.linkedin.com/jobs/search/?" + urlencode(params)

    def wait_for_login(self):
        self.page.goto("https://www.linkedin.com/feed/")
        told = False
        while any(x in self.page.url for x in ("login", "checkpoint", "authwall", "signup")):
            if not told:
                self.log("Please sign in to LinkedIn in the browser window. Waiting...")
                told = True
            self.pause(2, 2)
        self.log("Signed in.")

    def dump_debug(self, tag):
        DEBUG_DIR.mkdir(exist_ok=True)
        base = DEBUG_DIR / f"{tag}_{datetime.now():%Y%m%d_%H%M%S}"
        try:
            self.page.screenshot(path=f"{base}.png", full_page=True)
            Path(f"{base}.html").write_text(self.page.content(), encoding="utf-8")
            self.log(f"Debug saved: {base}.png / .html (URL: {self.page.url})")
        except Exception as e:
            self.log(f"Could not save debug files: {e}")

    def collect_job_ids(self):
        """Waits for results, scrolls the list and returns job IDs in page order."""
        try:
            self.page.wait_for_load_state("domcontentloaded", timeout=15000)
        except PWTimeout:
            pass
        ids = []

        def add(j):
            if j and j not in ids:
                ids.append(j)

        for _ in range(10):
            for jid in self.page.evaluate(COLLECT_IDS_JS):
                add(jid)
            for m in JOB_ID_PATTERNS.finditer(self.page.content()):
                add(next(g for g in m.groups() if g))
            self.page.evaluate(SCROLL_JS)
            self.pause(0.6, 1.0)
        return ids

    def process_job(self, job_id):
        p = self.page
        url = f"https://www.linkedin.com/jobs/view/{job_id}/"
        p.goto(url)
        self.pause(1, 2)

        h = p.locator(".job-details-jobs-unified-top-card__job-title, h1")
        title = clean_label(h.first.inner_text()) if h.count() else ""
        comp = p.locator(".job-details-jobs-unified-top-card__company-name")
        company = clean_label(comp.first.inner_text()) if comp.count() else ""
        parts = [x.strip() for x in p.title().split("|")]  # "Title | Company | LinkedIn"
        if not title and parts:
            title = parts[0]
        if not company and len(parts) > 2:
            company = parts[1]

        # "Applied N days ago" on the job page
        fb = p.locator(".artdeco-inline-feedback__message, .jobs-s-apply, .jobs-apply-button--top-card")
        if any(self.looks_applied(t) for t in fb.all_inner_texts()):
            self.write_log(job_id, title, company, "already_applied", url)
            return False

        if any(w.lower() in title.lower() for w in self.cfg["title_blacklist"] if w) or \
           any(c.lower() in company.lower() for c in self.cfg["company_blacklist"] if c):
            self.write_log(job_id, title, company, "skipped_blacklist", url)
            return False

        btn = p.locator(EASY_APPLY_BTN).first
        if not btn.count():
            ea = re.compile(r"Easy Apply", re.I)
            btn = p.get_by_role("button", name=ea).or_(p.get_by_role("link", name=ea)).filter(visible=True).first
        if not btn.count():
            self.write_log(job_id, title, company, "skipped_not_easy_apply", url)
            return False
        return self.run_apply(btn, job_id, title, company, url)

    def run_apply(self, btn, job_id, title, company, url):
        """Clicks Easy Apply, walks through the dialog, logs the result."""
        btn.click()
        try:
            status = self.apply_modal(title, company)
        except SkipJob:
            status = "skipped_unknown_question"
        except PWTimeout:
            status = "skipped_timeout"
            self.dump_debug(f"timeout_{job_id}")
        except Stopped:
            raise
        except Exception as e:
            status = "skipped_error"
            self.log(f"   error: {e}")
            self.dump_debug(f"error_{job_id}")
        if status not in ("applied", "dry_run"):
            self.discard()
        self.write_log(job_id, title, company, status, url)
        return status == "applied"

    def collect_cards(self):
        """Job cards on the search page, in list order: [{id, text}]."""
        try:
            self.page.wait_for_selector(CARD_SEL, timeout=15000)
        except PWTimeout:
            return []
        cards, ids, stable = [], set(), 0
        for _ in range(8):
            before = len(cards)
            for c in self.page.evaluate(CARDS_JS):
                if c["id"] not in ids:
                    ids.add(c["id"])
                    cards.append(c)
            stable = stable + 1 if len(cards) == before else 0
            if stable >= 2 or len(cards) >= 25:
                break
            self.page.evaluate(SCROLL_JS)
            self.pause(0.4, 0.4, fixed=True)
        return cards

    def process_card(self, info, search_url):
        """Works on the search page: decides from the card text, clicks the card, applies in the right pane."""
        p = self.page
        job_id = info["id"]
        url = f"https://www.linkedin.com/jobs/view/{job_id}/"
        lines = [l.strip() for l in info["text"].splitlines() if l.strip() and l.strip() != "·"]
        title = clean_label(lines[0]) if lines else ""
        company = clean_label(lines[1]) if len(lines) > 1 else ""

        # decisions without clicking
        if self.looks_applied(info["text"]):
            self.write_log(job_id, title, company, "already_applied", url)
            return False
        if not any(l == "Easy Apply" for l in lines):
            self.write_log(job_id, title, company, "skipped_not_easy_apply", url)
            return False
        if any(w.lower() in title.lower() for w in self.cfg["title_blacklist"] if w) or \
           any(c.lower() in company.lower() for c in self.cfg["company_blacklist"] if c):
            self.write_log(job_id, title, company, "skipped_blacklist", url)
            return False

        card = p.locator(f"[role='button'][componentkey='job-card-component-ref-{job_id}']").first
        if not card.count():  # list was re-rendered (e.g. after an error) - reload the search page
            p.goto(search_url)
            self.collect_cards()
            card = p.locator(f"[role='button'][componentkey='job-card-component-ref-{job_id}']").first
            if not card.count():
                self.write_log(job_id, title, company, "skipped_card_not_found", url)
                return False
        card.scroll_into_view_if_needed()
        card.click()

        # wait until the right pane shows THIS job
        for _ in range(40):
            if f"currentJobId={job_id}" in p.url:
                break
            self.pause(0.2, 0.2, fixed=True)
        self.pause(0.8, 1.5)

        btn = p.locator(EASY_APPLY_BTN).first
        try:
            btn.wait_for(timeout=10000)
        except PWTimeout:
            self.write_log(job_id, title, company, "skipped_not_easy_apply", url)
            return False
        return self.run_apply(btn, job_id, title, company, url)

    def run(self):
        count = 0
        seen = self.skip_ids()
        with sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(str(PROFILE_DIR), headless=False,
                                                        viewport={"width": 1280, "height": 900})
            self.page = ctx.pages[0] if ctx.pages else ctx.new_page()
            try:
                self.wait_for_login()
                for keywords, location in self.cfg["searches"]:
                    for n in range(int(self.cfg["max_pages"])):
                        if count >= int(self.cfg["max_applications"]):
                            break
                        self.log(f"== {keywords} / {location} - page {n + 1}")
                        surl = self.search_url(keywords, location, n * 25)
                        self.page.goto(surl)
                        self.pause(1, 2)

                        cards = self.collect_cards()
                        if cards:
                            new_cards = [c for c in cards if c["id"] not in seen]
                            self.log(f"   found {len(cards)} jobs, {len(new_cards)} new")
                            for c in new_cards:
                                if count >= int(self.cfg["max_applications"]):
                                    break
                                seen.add(c["id"])
                                try:
                                    if self.process_card(c, surl):
                                        count += 1
                                        self.pause(8, 20)
                                except Stopped:
                                    raise
                                except Exception as e:
                                    self.log(f"error: {str(e).splitlines()[0]}")
                                    self.discard()
                            continue

                        # fallback: old layout - open each job page directly
                        ids = self.collect_job_ids()
                        new_ids = [j for j in ids if j not in seen]
                        self.log(f"   found {len(ids)} jobs, {len(new_ids)} new")
                        if not ids:
                            self.dump_debug("no_jobs")
                            break
                        for job_id in new_ids:
                            if count >= int(self.cfg["max_applications"]):
                                break
                            seen.add(job_id)
                            try:
                                if self.process_job(job_id):
                                    count += 1
                                    self.pause(8, 20)
                            except Stopped:
                                raise
                            except Exception as e:
                                self.log(f"error: {e}")
                                self.discard()
                self.log(f"Done. Applications sent: {count}.")
            except Stopped:
                self.log(f"Stopped. Applications sent: {count}.")
            finally:
                ctx.close()


# ============================== WINDOW ==============================

class App:
    def __init__(self, root):
        self.root = root
        self.migrated = migrate_old_files()
        self.cfg = load_config()
        self.uiq = queue.Queue()
        self.stop_event = threading.Event()
        self.worker = None

        root.title("Real Easy Apply")
        root.geometry("820x620")

        nb = ttk.Notebook(root)
        nb.pack(fill="both", expand=True, padx=8, pady=8)
        self.build_search_tab(nb)
        self.build_answers_tab(nb)
        self.build_log_tab(nb)
        self.nb = nb

        bar = ttk.Frame(root)
        bar.pack(fill="x", padx=8, pady=(0, 8))
        ttk.Button(bar, text="Save", command=self.on_save).pack(side="left")
        ttk.Button(bar, text="Open data folder", command=lambda: open_folder(BASE_DIR)).pack(side="left", padx=6)
        self.start_btn = ttk.Button(bar, text="▶ Start", command=self.on_start)
        self.start_btn.pack(side="right")
        self.stop_btn = ttk.Button(bar, text="■ Stop", command=self.on_stop, state="disabled")
        self.stop_btn.pack(side="right", padx=6)

        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.append_log(f"Data folder: {BASE_DIR}")
        for src in self.migrated:
            self.append_log(f"Copied from the old location: {src} (the old copy can be deleted)")
        root.after(100, self.poll)

    def save(self):
        err = save_config(self.cfg)
        if err:
            self.append_log(err)
            if hasattr(self, "v_status"):
                self.v_status.set("NOT saved - see the Log tab")
            messagebox.showerror("Save failed", err)
        return err is None

    # --- tabs ---
    def build_search_tab(self, nb):
        f = ttk.Frame(nb, padding=10)
        nb.add(f, text="Search")
        c = self.cfg

        ttk.Label(f, text="Searches (one per line: job title | location)").grid(row=0, column=0, columnspan=4, sticky="w")
        self.searches_txt = tk.Text(f, height=6, width=80)
        self.searches_txt.grid(row=1, column=0, columnspan=4, sticky="we", pady=(2, 8))
        self.searches_txt.insert("1.0", "\n".join(f"{k} | {l}" for k, l in c["searches"]))

        self.v_date = tk.StringVar(value=c["date_posted"])
        self.v_work = tk.StringVar(value=c["work_type"])
        self.v_max = tk.StringVar(value=str(c["max_applications"]))
        self.v_speed = tk.StringVar(value=c.get("speed", "Normal"))
        self.v_pages = tk.StringVar(value=str(c["max_pages"]))
        self.v_phone = tk.StringVar(value=c["phone"])
        self.v_confirm = tk.BooleanVar(value=c["confirm_before_submit"])
        self.v_dry = tk.BooleanVar(value=c["dry_run"])
        self.v_unfollow = tk.BooleanVar(value=c["unfollow_company"])
        self.v_retry = tk.BooleanVar(value=c.get("retry_skipped", True))
        self.v_skipopt = tk.BooleanVar(value=c.get("skip_optional", True))
        self.v_askch = tk.BooleanVar(value=c.get("ask_choices", True))
        self.v_tbl = tk.StringVar(value=", ".join(c["title_blacklist"]))
        self.v_cbl = tk.StringVar(value=", ".join(c["company_blacklist"]))

        rows = [
            ("Date posted", ttk.Combobox(f, textvariable=self.v_date, values=list(DATE_POSTED), state="readonly")),
            ("Workplace type", ttk.Combobox(f, textvariable=self.v_work, values=list(WORK_TYPE), state="readonly")),
            ("Speed (Fast = higher ban risk)", ttk.Combobox(f, textvariable=self.v_speed, values=list(SPEED), state="readonly")),
            ("Max applications per run", ttk.Spinbox(f, from_=1, to=100, textvariable=self.v_max, width=8)),
            ("Pages per search (25 jobs each)", ttk.Spinbox(f, from_=1, to=40, textvariable=self.v_pages, width=8)),
            ("Phone (if the field is empty)", ttk.Entry(f, textvariable=self.v_phone, width=30)),
            ("Exclude job titles (comma-separated)", ttk.Entry(f, textvariable=self.v_tbl, width=60)),
            ("Exclude companies (comma-separated)", ttk.Entry(f, textvariable=self.v_cbl, width=60)),
        ]
        for i, (label, w) in enumerate(rows, start=2):
            ttk.Label(f, text=label).grid(row=i, column=0, sticky="w", pady=3)
            w.grid(row=i, column=1, columnspan=3, sticky="w", pady=3)

        r = len(rows) + 2
        ttk.Checkbutton(f, text="Confirm before submitting (off = submit automatically)", variable=self.v_confirm).grid(row=r, column=0, sticky="w", pady=(8, 0))
        ttk.Checkbutton(f, text="Dry run (don't submit)", variable=self.v_dry).grid(row=r + 1, column=0, sticky="w")
        ttk.Checkbutton(f, text="Don't follow the company", variable=self.v_unfollow).grid(row=r + 2, column=0, sticky="w")
        ttk.Checkbutton(f, text="Retry skipped jobs (unknown question, form error, dry run)",
                        variable=self.v_retry).grid(row=r + 3, column=0, columnspan=4, sticky="w")
        ttk.Checkbutton(f, text="Leave optional questions empty (no '*') if there is no saved answer",
                        variable=self.v_skipopt).grid(row=r + 4, column=0, columnspan=4, sticky="w")
        ttk.Checkbutton(f, text="Always ask me on Yes/No and dropdown questions (saved answer is pre-selected)",
                        variable=self.v_askch).grid(row=r + 5, column=0, columnspan=4, sticky="w")
        f.columnconfigure(1, weight=1)

    def build_answers_tab(self, nb):
        f = ttk.Frame(nb, padding=10)
        nb.add(f, text="Answers")
        ttk.Label(f, text="Key = part of the question text (case-insensitive). If several keys match, "
                          "the longest one wins.\nClick a row to edit it. Fields pre-filled by LinkedIn "
                          "are never overwritten.", foreground="#555").pack(side="top", anchor="w")

        # editor is packed BEFORE the table at the bottom, so it is always visible (Windows scaling)
        ed = ttk.Frame(f)
        ed.pack(side="bottom", fill="x", pady=(6, 0))
        self.v_key = tk.StringVar()
        self.v_ans = tk.StringVar()
        self.v_status = tk.StringVar()
        ttk.Label(ed, text="Question contains:").grid(row=0, column=0, sticky="w")
        ttk.Entry(ed, textvariable=self.v_key).grid(row=0, column=1, sticky="we", padx=4, pady=2)
        ttk.Label(ed, text="Answer:").grid(row=1, column=0, sticky="w")
        ans_entry = ttk.Entry(ed, textvariable=self.v_ans)
        ans_entry.grid(row=1, column=1, sticky="we", padx=4, pady=2)
        ans_entry.bind("<Return>", lambda _: self.on_answer_set())
        ttk.Button(ed, text="Add / Update", command=self.on_answer_set).grid(row=0, column=2, padx=4, sticky="we")
        ttk.Button(ed, text="Delete selected", command=self.on_answer_del).grid(row=1, column=2, padx=4, sticky="we")
        ttk.Button(ed, text="Clear", command=lambda: (self.v_key.set(""), self.v_ans.set(""),
                                                      self.tree.selection_remove(self.tree.selection()))
                   ).grid(row=0, column=3, rowspan=2, padx=4, sticky="ns")
        ttk.Label(ed, textvariable=self.v_status, foreground="#2a7").grid(row=2, column=0, columnspan=4, sticky="w")
        ed.columnconfigure(1, weight=1)

        box = ttk.Frame(f)
        box.pack(side="top", fill="both", expand=True, pady=6)
        self.tree = ttk.Treeview(box, columns=("key", "answer"), show="headings", height=8, selectmode="extended")
        self.tree.heading("key", text="Question contains")
        self.tree.heading("answer", text="Answer")
        self.tree.column("key", width=420)
        self.tree.column("answer", width=240)
        sb = ttk.Scrollbar(box, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.bind("<<TreeviewSelect>>", self.on_tree_select)
        self.tree.bind("<Delete>", lambda _: self.on_answer_del())
        self.refresh_tree()

    def build_log_tab(self, nb):
        f = ttk.Frame(nb, padding=10)
        nb.add(f, text="Log")
        self.log_txt = tk.Text(f, state="disabled", wrap="word")
        self.log_txt.pack(fill="both", expand=True)

    # --- answers ---
    def refresh_tree(self, select=None):
        self.tree.delete(*self.tree.get_children())
        for k, v in sorted(self.cfg["answers"].items()):
            iid = self.tree.insert("", "end", values=(k, v))
            if k == select:
                self.tree.selection_set(iid)
                self.tree.see(iid)

    def on_tree_select(self, _):
        sel = self.tree.selection()
        if sel:
            k, v = self.tree.item(sel[0], "values")
            self.v_key.set(str(k))
            self.v_ans.set(str(v))

    def on_answer_set(self):
        k = norm(self.v_key.get())
        if not k:
            self.v_status.set("Type the question (or a part of it) first.")
            return
        existed = k in self.cfg["answers"]
        self.cfg["answers"][k] = self.v_ans.get().strip()
        ok = self.save()
        self.refresh_tree(select=k)
        if ok:
                self.v_status.set(f"{'Updated' if existed else 'Added'}: {k} -> {self.cfg['answers'][k]}")

    def on_answer_del(self):
        keys = [str(self.tree.item(i, "values")[0]) for i in self.tree.selection()]
        if not keys and norm(self.v_key.get()) in self.cfg["answers"]:
            keys = [norm(self.v_key.get())]
        if not keys:
            self.v_status.set("Select a row in the table first.")
            return
        for k in keys:
            self.cfg["answers"].pop(k, None)
        ok = self.save()
        self.v_key.set("")
        self.v_ans.set("")
        self.refresh_tree()
        if ok:
            self.v_status.set("Deleted: " + ", ".join(keys))

    # --- settings ---
    def collect(self):
        c = self.cfg
        searches = []
        for line in self.searches_txt.get("1.0", "end").splitlines():
            if line.strip():
                kw, _, loc = line.partition("|")
                searches.append([kw.strip(), loc.strip()])
        c["searches"] = searches
        c["date_posted"] = self.v_date.get()
        c["work_type"] = self.v_work.get()
        c["max_applications"] = int(self.v_max.get() or 15)
        c["speed"] = self.v_speed.get()
        c["max_pages"] = int(self.v_pages.get() or 4)
        c["phone"] = self.v_phone.get().strip()
        c["confirm_before_submit"] = self.v_confirm.get()
        c["dry_run"] = self.v_dry.get()
        c["unfollow_company"] = self.v_unfollow.get()
        c["retry_skipped"] = self.v_retry.get()
        c["skip_optional"] = self.v_skipopt.get()
        c["ask_choices"] = self.v_askch.get()
        c["title_blacklist"] = [s.strip() for s in self.v_tbl.get().split(",") if s.strip()]
        c["company_blacklist"] = [s.strip() for s in self.v_cbl.get().split(",") if s.strip()]

    def on_save(self):
        self.collect()
        self.save()
        self.append_log("Settings saved.")

    # --- run ---
    def on_start(self):
        self.collect()
        self.save()
        self.stop_event.clear()
        self.start_btn.config(state="disabled")
        self.stop_btn.config(state="normal")
        self.nb.select(2)
        bot = Bot(self.cfg, self.uiq, self.stop_event)

        def target():
            try:
                bot.run()
            except Exception as e:
                msg = str(e)
                if "closed" in msg.lower():
                    self.uiq.put(("log", "Browser was closed."))
                else:
                    self.uiq.put(("log", f"Fatal error: {msg.splitlines()[0]}"))
            finally:
                self.uiq.put(("done",))

        self.worker = threading.Thread(target=target, daemon=True)
        self.worker.start()

    def on_stop(self):
        self.stop_event.set()
        self.append_log("Stopping...")

    def on_close(self):
        self.stop_event.set()
        self.collect()
        save_config(self.cfg)
        self.root.destroy()

    # --- queue from the worker thread ---
    def append_log(self, msg):
        self.log_txt.config(state="normal")
        self.log_txt.insert("end", f"{datetime.now():%H:%M:%S}  {msg}\n")
        self.log_txt.see("end")
        self.log_txt.config(state="disabled")

    def poll(self):
        try:
            while True:
                msg = self.uiq.get_nowait()
                if msg[0] == "log":
                    self.append_log(msg[1])
                elif msg[0] == "ask":
                    self.handle_ask(*msg[1:])
                elif msg[0] == "done":
                    self.start_btn.config(state="normal")
                    self.stop_btn.config(state="disabled")
        except queue.Empty:
            pass
        self.root.after(100, self.poll)

    def bring_front(self, win):
        win.lift()
        win.attributes("-topmost", True)
        win.after(300, lambda: win.attributes("-topmost", False))

    def handle_ask(self, kind, payload, reply):
        self.bring_front(self.root)
        if kind == "confirm":
            reply.put(messagebox.askyesno("Submit application?",
                                          f"{payload['job']}\n{payload['company']}\n\nSubmit?"))
        elif kind == "manual":
            reply.put(messagebox.askyesno(
                "Action needed",
                f"{payload['job']}\n\n{payload['reason']}\n\n"
                "Fix the form in the browser, then click Yes to continue.\n"
                "No - skip this job."))
        elif kind == "question":
            self.question_dialog(payload, reply)

    def question_dialog(self, payload, reply):
        win = tk.Toplevel(self.root)
        win.title("New question")
        win.geometry("560x300")
        win.transient(self.root)
        win.grab_set()
        self.bring_front(win)

        ttk.Label(win, text=payload["job"], foreground="#555").pack(anchor="w", padx=10, pady=(10, 0))
        ttk.Label(win, text=payload["question"], wraplength=530, font=("", 11, "bold")).pack(anchor="w", padx=10, pady=8)

        multi = payload.get("multi")
        if multi:
            win.geometry("560x520")
        v_ans = tk.StringVar()
        if payload.get("suggested"):
            ttk.Label(win, text=f"Saved answer pre-selected (key: '{payload.get('key')}')",
                      foreground="#2a7").pack(anchor="w", padx=10)
        lb = None
        if multi:
            ttk.Label(win, text="Click to select one or more (click again to unselect):").pack(anchor="w", padx=10)
            frm = ttk.Frame(win)
            lb = tk.Listbox(frm, selectmode="multiple", height=12, exportselection=False)
            for o in payload["options"]:
                lb.insert("end", o)
                if o in (payload.get("suggested") or []):
                    lb.selection_set("end")
            sb = ttk.Scrollbar(frm, orient="vertical", command=lb.yview)
            lb.configure(yscrollcommand=sb.set)
            lb.pack(side="left", fill="both", expand=True)
            sb.pack(side="right", fill="y")
            w = frm
        elif payload["options"]:
            w = ttk.Combobox(win, textvariable=v_ans, values=payload["options"], state="readonly", width=60)
            v_ans.set(payload.get("suggested") or "")
        else:
            w = ttk.Entry(win, textvariable=v_ans, width=62)
        w.pack(anchor="w", padx=10, fill="x" if multi else None)
        (lb or w).focus_set()

        v_save = tk.BooleanVar(value=True)
        v_key = tk.StringVar(value=payload.get("key") or norm(payload["question"]))
        ttk.Checkbutton(win, text="Remember this answer. Key (can be shortened to the core of the question):",
                        variable=v_save).pack(anchor="w", padx=10, pady=(12, 2))
        ttk.Entry(win, textvariable=v_key, width=62).pack(anchor="w", padx=10)

        done = {"sent": False}

        def answer():
            ans = "; ".join(lb.get(i) for i in lb.curselection()) if lb is not None else v_ans.get().strip()
            if not ans:
                return
            if v_save.get() and norm(v_key.get()):
                self.cfg["answers"][norm(v_key.get())] = ans
                self.save()
                self.refresh_tree()
            done["sent"] = True
            reply.put(ans)
            win.destroy()

        def skip():
            if not done["sent"]:
                done["sent"] = True
                reply.put(None)
            win.destroy()

        btns = ttk.Frame(win)
        btns.pack(fill="x", padx=10, pady=14)
        ttk.Button(btns, text="Answer", command=answer).pack(side="right")
        ttk.Button(btns, text="Skip this job", command=skip).pack(side="right", padx=6)

        def leave_empty():
            done["sent"] = True
            reply.put("")
            win.destroy()

        ttk.Button(btns, text="Leave empty", command=leave_empty).pack(side="left")
        if not multi:
            win.bind("<Return>", lambda _: answer())
        win.protocol("WM_DELETE_WINDOW", skip)


if __name__ == "__main__":
    root = tk.Tk()
    App(root)
    root.mainloop()
