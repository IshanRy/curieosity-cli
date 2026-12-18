"""`curieosity` on its own: a home screen you drive with the arrow keys.

Everything here runs the same commands as the terminal does (`curieosity quiz …`,
`curieosity plan done 2` …) through cli.main, so a menu can never drift from what
the commands really do. It only saves you remembering and typing them.
"""
from __future__ import annotations

import datetime as _dt
import os
import time

from . import config, look, menu, notebooks as nbmod, opening, planner
from .store import Store


def _ui():
    from . import cli
    return cli


def _style():
    cli = _ui()
    return {"bold": cli.bold, "dim": cli.dim, "accent": lambda x: look.fg("blue", x)}


def pick(items, title="", hint="", start=0):
    return menu.pick(items, title=title, hint=hint, start=start, style=_style())


def run_cmd(*argv, wait=True):
    """Run a curieosity command as if it were typed, then come back here."""
    cli = _ui()
    print()
    try:
        cli.main([str(a) for a in argv])
    except SystemExit as e:
        if e.code not in (None, 0):
            print(cli.red(str(e.code)))
    except KeyboardInterrupt:
        print()
    if wait:
        menu.pause(cli.dim)


def ask(prompt, default=""):
    return _ui()._ask_input(prompt, default)


# ── what to do next ─────────────────────────────────────────────────────────
_START = {"learn": "learn", "quiz": "quiz", "review": "quiz", "flashcards": "flashcards",
          "test": "diagnostic"}


def start_block(i, block):
    """Do one block of today's plan, then offer to tick it off."""
    act, topic = block["activity"], block["topic"]
    kind = _START.get(act, "learn")
    if kind == "learn":
        run_cmd("chat", "--start", f"teach me {topic}", wait=False)
    elif kind == "quiz":
        run_cmd("quiz", *topic.split(), "-n", "5", wait=False)
    elif kind == "flashcards":
        run_cmd("flashcards", *topic.split(), wait=False)
    else:
        run_cmd("diagnostic", wait=False)
    if pick(["Yes, mark it done", "Not yet"], title=f"\nDone with {act} {topic}?") == 0:
        run_cmd("plan", "done", i, wait=True)


def suggestion(c, nb, plan, todo, gaps):
    """The single most useful thing to do now. -> (label, action)"""
    if not c.store.notebook_files(nb["id"]):
        return ("Add your notes: open the notebook folder and drop files in",
                lambda: open_folder(nb))
    if todo:
        day, b = todo[0]
        return (f"Today's plan: {b['activity']} {b['topic']}  ({b['minutes']} min)",
                lambda: start_block(1, b))
    checks = c.store.due_checkups()
    if checks:
        return (f"{len(checks)} gap check-up{'s' if len(checks) != 1 else ''} due: a quick question each",
                lambda: run_cmd("quiz", "--gaps"))
    never = [g for g in gaps if not (g["step"] or 0)]
    if never:
        g = never[0]
        return (f"Fix a gap: {g['description']}", lambda: run_cmd("fix", g["id"]))
    if not plan:
        has_quiz = any(at for _q, at in c.store.quizzes_for(nb["id"]))
        if not has_quiz:
            return ("Take the diagnostic: one question per topic, then a study plan built from it",
                    lambda: plan_menu(c, nb))
        return ("Make a study plan from your quiz results", lambda: run_cmd("plan", "new"))
    return ("You're on top of today: quick 5-question quiz on everything", lambda: run_cmd("quiz"))


# ── sub-menus ───────────────────────────────────────────────────────────────
def _topics(c, nb, plan):
    """Topic choices: everything, the plan's weakest topics, or type one."""
    rows = [("Everything in this notebook", "")]
    names = [""]
    if plan:
        weak = sorted(plan.get("topics", []), key=lambda t: (t.get("mastery") is not None, t.get("mastery") or 0))
        for t in weak[:6]:
            known = "not tested" if t.get("mastery") is None else f"{round(t['mastery'])}% known"
            rows.append((t["topic"], known))
            names.append(t["topic"])
    open_gaps = c.store.open_count()
    if open_gaps:
        rows.insert(1, ("My gaps", f"one question on each of your {min(open_gaps, 10)} strongest"))
        names.insert(1, "\x00gaps")
    rows.append(("Type a topic…", ""))
    i = pick(rows, title="\nWhich topic?")
    if i is None:
        return None
    if i == len(rows) - 1:
        t = ask("  topic").strip()
        return t or None
    return names[i]


def quiz_menu(c, nb, plan):
    topic = _topics(c, nb, plan)
    if topic is None:
        return
    sizes = [("5 questions", "5", "medium"), ("10 questions", "10", "medium"),
             ("3 quick ones", "3", "easy"), ("5 hard ones", "5", "hard")]
    j = pick([s[0] for s in sizes], title="\nHow many?")
    if j is None:
        return
    _, n, diff = sizes[j]
    if topic == "\x00gaps":
        run_cmd("quiz", "--gaps", "-n", n, "--difficulty", diff)
        return
    run_cmd("quiz", *topic.split(), "-n", n, "--difficulty", diff)


def flashcards_menu(c, nb, plan):
    topic = _topics(c, nb, plan)
    if topic is None:
        return
    if topic == "\x00gaps":
        topic = ""
    run_cmd("flashcards", *topic.split(), "-n", "10")


def _exam_date():
    while True:
        s = ask("  exam date, YYYY-MM-DD (Enter if there isn't one)").strip()
        if not s:
            return None
        try:
            d = _dt.date.fromisoformat(s)
        except ValueError:
            print("  that isn't a date like 2027-05-12")
            continue
        if d <= _dt.date.today():
            print("  that's not in the future")
            continue
        return s


def _minutes():
    opts = ["30 minutes a day", "45", "60", "90", "120"]
    vals = [30, 45, 60, 90, 120]
    i = pick(opts, title="\nHow long can you study each day?", start=2)
    return None if i is None else vals[i]


def plan_menu(c, nb):
    plan, done, _ = planner.current(c, nb)
    if not plan:
        i = pick([("Take the diagnostic first", "one question per topic; the plan aims at what you got wrong"),
                  ("Make a plan straight away", "from your notes and any quizzes so far")],
                 title="\nNo study plan yet")
        if i is None:
            return
        exam = _exam_date()
        mins = _minutes()
        if mins is None:
            return
        extra = (["--exam", exam] if exam else ["--days", "14"]) + ["--minutes", mins]
        run_cmd(*(["diagnostic"] if i == 0 else ["plan", "new"]), *extra)
        return
    while True:
        plan, done, _ = planner.current(c, nb)
        todo = _ui()._today_blocks(plan, done)
        today = time.strftime("%Y-%m-%d")
        rows = [(f"{b['activity']} {b['topic']}",
                 f"{b['minutes']} min" + (f" · from {day['date'][5:]}" if day["date"] < today else ""))
                for day, b in todo]
        extra = ["See the whole plan", "Make a new plan", "Drop a topic I don't need"]
        title = ("\nToday's plan — pick a block to start it" if todo
                 else "\nNothing left for today")
        i = pick(rows + extra, title=title)
        if i is None:
            return
        if i < len(rows):
            day, b = todo[i]
            j = pick(["Start it now", "Mark it done", "Back"], title=f"\n{b['activity']} {b['topic']}")
            if j == 0:
                start_block(i + 1, b)
            elif j == 1:
                run_cmd("plan", "done", i + 1)
            continue
        k = i - len(rows)
        if k == 0:
            run_cmd("plan", "show", "--days-ahead", "14")
        elif k == 1:
            exam = _exam_date()
            mins = _minutes()
            if mins is not None:
                run_cmd("plan", "new", *(["--exam", exam] if exam else []), "--minutes", mins)
        else:
            names = [t["topic"] for t in plan.get("topics", [])]
            t = pick(names, title="\nDrop which topic? (it won't come back in this notebook)")
            if t is not None:
                run_cmd("plan", "drop", names[t])


def gaps_menu(c, nb):
    cli = _ui()
    while True:
        open_ = sorted(c.store.open_misconceptions(limit=200),
                       key=lambda g: (Store.urgency(g)[0], g["notebook_id"] != nb["id"], Store.urgency(g)[1:]))
        if not open_:
            print(cli.green("\nNo open gaps. ") + cli.dim("Wrong quiz answers and wrong statements in chat land here."))
            menu.pause(cli.dim)
            return
        rows = [(g["description"], f"{Store.status(g)} · seen {g['seen']}×") for g in open_[:20]]
        i = pick(rows + ["See all of them, with history"], title=f"\n{len(open_)} open gaps — most urgent first")
        if i is None:
            return
        if i == len(rows):
            run_cmd("gaps", "--all")
            continue
        g = open_[i]
        print("\n" + cli._wrap(g["description"], "  "))
        if g.get("correction"):
            print(cli.dim(cli._wrap("right idea: " + g["correction"], "  ")))
        j = pick(["Re-learn it now", "I've got it, close it", "Back"], title="")
        if j == 0:
            run_cmd("fix", g["id"])
        elif j == 1:
            c.store.resolve_misconception(g["id"])
            print(cli.green("  closed"))


def open_folder(nb):
    cli = _ui()
    if nbmod.reveal(nb["path"]):
        print(cli.dim(f"\nOpened {nb['path']} in Finder. Drop your notes in; Curieosity reads them next time."))
    else:
        print(f"\nPut your notes in: {nb['path']}")
    menu.pause(cli.dim)


def notebook_menu(c, nb):
    cli = _ui()
    nbs = [x for x in nbmod.discover(c.store) if os.path.isdir(x["path"])]
    rows = [("Add files: open this notebook's folder", ""), ("What's in this notebook", ""),
            ("Check my notes for mistakes", "wrong facts, files that disagree")]
    rows += [(("● " if x["path"] == nb["path"] else "  ") + x["name"], f"{x.get('n_files', 0)} files")
             for x in nbs]
    rows.append(("New notebook…", ""))
    i = pick(rows, title=f"\nNotebook: {nb['name']}")
    if i is None:
        return
    if i == 0:
        open_folder(nb)
    elif i == 1:
        run_cmd("sources")
    elif i == 2:
        run_cmd("check")
    elif i == len(rows) - 1:
        name = ask("  name (e.g. Chem paper 2)").strip()
        if name:
            run_cmd("new", name)
    else:
        target = nbs[i - 3]
        if target["path"] != nb["path"]:
            nbmod.use(c.cfg, c.store, target)
            print(cli.dim(f"\nswitched to {target['name']}"))
            time.sleep(0.6)


def settings_menu(c):
    cli = _ui()
    while True:
        cfg = config.load()
        notes_only = bool(cfg.get("notes_only"))
        rows = [("Check everything works", "curieosity doctor"),
                ("Change models or API keys", "curieosity setup"),
                (f"Answers: {'notes only' if notes_only else 'notes + general knowledge'}",
                 "Enter to switch"),
                ("Why was the last answer like that?", "curieosity trace"),
                ("Every command", "curieosity --help")]
        i = pick(rows, title="\nSettings")
        if i is None:
            return
        if i == 0:
            run_cmd("doctor")
        elif i == 1:
            run_cmd("setup")
        elif i == 2:
            cfg["notes_only"] = not notes_only
            config.save(cfg)
            print(cli.dim("  now: " + ("only what's in your notes" if cfg["notes_only"]
                                       else "your notes, plus standard knowledge on the same topics")))
            time.sleep(0.8)
        elif i == 3:
            run_cmd("trace")
        else:
            run_cmd("--help")


# ── home ────────────────────────────────────────────────────────────────────
def _first_run(cli):
    """Once ever: the supernova-to-seed opening, then setup if there's nothing set up yet."""
    cfg = config.load()
    configured = bool(cfg.get("providers"))
    if not cfg.get("first_run_done"):
        if opening.fits():
            menu.clear()
            opening.first(setup_next=not configured)
            print()
        cfg = config.load()
        cfg["first_run_done"] = True
        cfg["last_opening"] = time.strftime("%Y-%m-%d") if not configured else cfg.get("last_opening")
        config.save(cfg)
    if not configured:
        if not opening.fits():
            menu.clear()
        run_cmd("setup", wait=False)
        if not config.load().get("providers"):
            return False
    return True


def _art_on() -> bool:
    return opening.fits()


def run(embedded=False):
    """The menu screen. `embedded`: opened from the prompt (/home), so leaving it,
    or choosing Chat, goes back there."""
    cli = _ui()
    if not embedded and not _first_run(cli):
        return 0
    last = 0
    while True:
        c = cli._curieosity(need_model=False)
        nb = cli._notebook(c)
        plan, done, _ = planner.current(c, nb)
        todo = cli._today_blocks(plan, done) if plan else []
        gaps = sorted(c.store.open_misconceptions(limit=200),
                      key=lambda g: (Store.urgency(g)[0], g["notebook_id"] != nb["id"], Store.urgency(g)[1:]))
        n_files = len(c.store.notebook_files(nb["id"]))
        sug_label, sug_action = suggestion(c, nb, plan, todo, gaps)
        from . import teach
        items = [
            ("★ " + sug_label, "suggested"),
            ("▶ Start teaching", teach.start_detail(c, nb) if n_files else "add notes first"),
            ("Chat with Curieosity", "ask anything about your notes"),
            ("Quiz me", "marked as you go; mistakes become gaps"),
            ("Study plan", f"{len(todo)} left today" if plan else "not made yet"),
            ("Flashcards", "reviewed here, saved for Anki"),
            ("My gaps", f"{len(gaps)} open" if gaps else "none yet"),
            ("Today's mistakes, explained", "curieosity review"),
            ("Notebook", f"{nb['name']} · switch, new, add files"),
            ("Settings", "models, notes-only, health check"),
        ]
        rows = items + [("Back to the prompt", "/ for every command") if embedded else ("Quit", "")]
        status = (f"{nb['name']} · {n_files} file{'s' if n_files != 1 else ''} · {len(gaps)} open gap"
                  f"{'s' if len(gaps) != 1 else ''}"
                  + (f" · {len(todo)} plan block{'s' if len(todo) != 1 else ''} left today" if plan else ""))
        hint = "↑↓ move · Enter choose · 1–9 jump · " + ("q back to the prompt" if embedded else "q quit")
        art = _art_on()
        menu.clear()
        if art:
            cfg = config.load()
            today = time.strftime("%Y-%m-%d")
            if cfg.get("last_opening") != today:
                obj = opening.pick_object()
                cfg["last_opening"], cfg["opening_object"] = today, obj
                config.save(cfg)
                opening.daily([r[0] for r in rows], hint, status, obj)
                menu.clear()
            obj = config.load().get("opening_object")
            i = menu.pick(rows, title=" " * opening.LEFT + cli.dim(status), start=last, hint=hint,
                          style=_style(), left=opening.left_art(obj), left_w=opening.LEFT)
        else:
            print(cli.red(cli.bold("Cu²⁺")) + "  " + cli.bold(nb["name"]) + cli.dim("   " + status.split(" · ", 1)[-1]))
            print()
            i = pick(rows, start=last, hint=hint)
        if i is None or i == len(items) or (embedded and i == 2):
            menu.clear()
            return 0
        last = i
        try:
            if i == 0:
                sug_action()
            elif i == 1:
                run_cmd("teach", wait=False)
            elif i == 2:
                run_cmd("chat", wait=False)
            elif i == 3:
                quiz_menu(c, nb, plan)
            elif i == 4:
                plan_menu(c, nb)
            elif i == 5:
                flashcards_menu(c, nb, plan)
            elif i == 6:
                gaps_menu(c, nb)
            elif i == 7:
                run_cmd("review")
            elif i == 8:
                notebook_menu(c, nb)
            elif i == 9:
                settings_menu(c)
        except KeyboardInterrupt:
            print()
