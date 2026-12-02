"""A stateful stand-in for the store CLI, for the meeting-merge tests.

`FakeStore` keeps entries as real files under `<root>/memory/entries/...` and
answers the CLI calls the daemon makes: `add --update <id>` (title and body
replaced; people, tags and source ids merged; date and type kept, as the real
CLI does), `add` by source id (a same-type entry carrying the first id is
refreshed, else a new entry), and `slugs list --kind person`. Nothing here
touches a real store. All names, ids and titles are placeholders.
"""
import re
from pathlib import Path

import yaml


class Result:
    def __init__(self, stdout="", returncode=0, stderr=""):
        self.stdout, self.returncode, self.stderr = stdout, returncode, stderr


def _split(value):
    return [v for v in (value or "").split(",") if v]


def _flags(args):
    out, i = {}, 1
    while i < len(args):
        if args[i].startswith("--"):
            if args[i] in ("--force-new",):
                out[args[i]] = True
                i += 1
            else:
                out[args[i]] = args[i + 1]
                i += 2
        else:
            i += 1
    return out


class FakeStore:
    def __init__(self, root):
        self.root = Path(root)
        self.dir = self.root / "memory" / "entries" / "2026" / "12"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.calls = []        # (args, stdin) of every add
        self.slugs = set()

    # --- files ---
    def path(self, entry_id):
        found = list((self.root / "memory" / "entries").rglob(f"{entry_id}.md"))
        return found[0] if found else None

    def write(self, entry_id, etype="meeting", source_ids=(), people=(),
              title="Weekly planning", body="Launch is on the 15th.\n",
              date="2026-12-03", tags=("auto-captured",)):
        front = {"id": entry_id, "date": date, "type": etype, "title": title,
                 "people": list(people), "tags": list(tags),
                 "source_ids": list(source_ids)}
        path = self.path(entry_id) or self.dir / f"{entry_id}.md"
        path.write_text(f"---\n{yaml.safe_dump(front)}---\n{body}")

    def read(self, entry_id):
        parts = self.path(entry_id).read_text().split("---", 2)
        return yaml.safe_load(parts[1]), parts[2].strip()

    def ids(self):
        return sorted(p.stem for p in
                      (self.root / "memory" / "entries").rglob("*.md"))

    def raw(self, entry_id):
        return self.path(entry_id).read_text()

    def writes(self):
        return [a for a, _ in self.calls]

    # --- the CLI ---
    def cli(self, store, args, stdin_text=None, timeout=120):
        if args[:2] == ["slugs", "list"]:
            rows = "".join(f"   3  {s}  (last seen 2026-12-01)\n"
                           for s in sorted(self.slugs))
            return Result(rows)
        if args[0] != "add":
            return Result("", 1, "unsupported")
        self.calls.append((list(args), stdin_text))
        flags = _flags(args)
        body = (stdin_text or flags.get("--body") or "").strip()
        sids = _split(flags.get("--source-ids"))
        target = None
        if "--update" in flags:
            target = flags["--update"]
            if self.path(target) is None:
                return Result("", 1, f"--update: no entry with id '{target}'")
        else:
            for path in sorted((self.root / "memory" / "entries").rglob("*.md")):
                fm = yaml.safe_load(path.read_text().split("---", 2)[1])
                if (set(fm.get("source_ids") or []) & set(sids)
                        and fm.get("type") == flags.get("--type")):
                    target = fm["id"]
                    break
        if target:
            fm, old = self.read(target)
            before = (dict(fm), old)
            fm["title"] = flags["--title"]
            for key, flag in (("people", "--people"), ("tags", "--tags"),
                              ("source_ids", "--source-ids")):
                merged = list(fm.get(key) or [])
                merged += [v for v in _split(flags.get(flag)) if v not in merged]
                fm[key] = merged
            if (fm, body) == before:
                return Result(f"✓ unchanged {target}\n")
            path = self.path(target)
            path.write_text(f"---\n{yaml.safe_dump(fm)}---\n{body}")
            return Result(f"✓ updated {target}\n")
        slug = re.sub(r"[^a-z0-9]+", "-", flags["--title"].lower()).strip("-")
        entry_id = f"{flags.get('--date', '2026-12-03')}-{slug}"[:80]
        n = 1
        while self.path(entry_id):
            n += 1
            entry_id = f"{entry_id}-{n}"
        self.write(entry_id, etype=flags.get("--type", "note"),
                   source_ids=sids, people=_split(flags.get("--people")),
                   title=flags["--title"], body=body,
                   date=flags.get("--date", "2026-12-03"),
                   tags=_split(flags.get("--tags")))
        return Result(f"✓ created {entry_id}\n")
