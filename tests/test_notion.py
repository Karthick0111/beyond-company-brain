"""Notion: the API exposes no sharing, so access comes only from the admin's section map."""
import dataclasses

import pytest

from app import config, knowledge
from app.connectors import notion
from app.connectors.base import SyncStats
from app.sync import run_notion
from tests.test_connectors import can_find, forbidden

EVERYONE = {"alice", "bob", "carol", "dave", "erin"}


def nid(n: int) -> str:
    h = f"{n:032x}"
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"


def rt(text):
    return [{"plain_text": text}]


def para(text, **extra):
    return {"id": nid(900 + len(text)), "type": "paragraph", "paragraph": {"rich_text": rt(text)}, **extra}


class FakeNotion:
    def __init__(self):
        self.pages, self.blocks, self.parents = {}, {}, {}
        self.body_reads = 0
        self.add(1, "Handbook", {"type": "workspace", "workspace": True}, [para("quokka-handbook welcome")])
        self.add(2, "Benefits", {"type": "page_id", "page_id": nid(1)}, [para("quokka-benefits dental")])
        self.add(3, "People Ops", {"type": "workspace", "workspace": True}, [para("quokka-people home")])
        # a database (id 50) inside People Ops, with one row
        self.parents[nid(50)] = {"type": "page_id", "page_id": nid(3)}
        self.add(4, "Salary bands", {"type": "database_id", "database_id": nid(50)}, [para("quokka-salary L5")],
                 props={"Level": {"type": "select", "select": {"name": "quokka-prop-senior"}}})
        # a page nested inside a toggle block (id 60) of the Handbook
        self.parents[nid(60)] = {"type": "page_id", "page_id": nid(1)}
        self.add(5, "Nested in toggle", {"type": "block_id", "block_id": nid(60)}, [para("quokka-nested")])
        self.add(6, "Stray page", {"type": "workspace", "workspace": True}, [para("quokka-stray")])
        # parent database not shared with the integration
        self.add(7, "Orphan row", {"type": "database_id", "database_id": nid(70)}, [para("quokka-orphan")])
        self.add(8, "Exec notes", {"type": "page_id", "page_id": nid(1)}, [para("quokka-exec")])
        self.add(9, "Trashed", {"type": "page_id", "page_id": nid(1)}, [para("quokka-trashed")], in_trash=True)

    def add(self, n, title, parent, blocks, props=None, **extra):
        self.pages[nid(n)] = {"object": "page", "id": nid(n), "parent": parent, "url": f"https://www.notion.so/{n}",
                              "last_edited_time": "2026-12-01T00:00:00Z",
                              "properties": {"Name": {"type": "title", "title": rt(title)}, **(props or {})}, **extra}
        self.blocks[nid(n)] = blocks

    def search_pages(self):
        return list(self.pages.values())

    def block_children(self, block_id):
        if block_id in self.pages:
            self.body_reads += 1
        return self.blocks.get(block_id, [])

    def _parent(self, raw_id):
        if raw_id not in self.parents:
            raise forbidden()
        return {"parent": self.parents[raw_id]}

    database = block = _parent


@pytest.fixture()
def ws(conn, monkeypatch):
    def set_access(text, classification=1):
        monkeypatch.setattr(notion, "settings", dataclasses.replace(config.settings, notion_access=text, notion_classification=classification))
    yield FakeNotion(), set_access
    for row in conn.execute("SELECT id FROM documents WHERE connector = 'notion'").fetchall():
        knowledge.delete_document(conn, row["id"])
    conn.execute("DELETE FROM connector_skips")
    conn.commit()


def readers(conn, who, term):
    return {u for u in list(EVERYONE) + ["admin"] if can_find(conn, who, u, term)}


def test_access_comes_only_from_the_section_map(conn, who, ws):
    api, set_access = ws
    set_access(f"https://www.notion.so/acme/Handbook-{nid(1).replace('-', '')}?pvs=4 = everyone ; "
               f"{nid(3)} = team:People, email:Carol@acme.test ; "
               f"{nid(8)} = role:executive, class:confidential")
    stats = SyncStats()
    run_notion(conn, api, stats)
    everyone = EVERYONE | {"admin"}
    assert readers(conn, who, "quokka-handbook") == everyone
    assert readers(conn, who, "quokka-benefits") == everyone             # child page inherits
    assert readers(conn, who, "quokka-nested") == everyone               # page inside a block inherits
    people = readers(conn, who, "quokka-people")
    assert "carol" in people and "erin" not in people and "alice" not in people
    assert readers(conn, who, "quokka-salary") == people                 # database row inherits via its database
    assert readers(conn, who, "quokka-prop-senior") == people            # row properties are indexed
    assert readers(conn, who, "quokka-exec") == {"dave"}                 # nearest section wins over the parent's "everyone"
    assert readers(conn, who, "quokka-stray") == set()                   # not under any mapped section
    assert readers(conn, who, "quokka-orphan") == set()                  # parent not visible: chain ends, not indexed
    assert readers(conn, who, "quokka-trashed") == set()
    assert stats.added == 6 and any("2 Notion page(s)" in n for n in stats.notes)
    hit = knowledge.search(conn, who("dave"), "quokka-exec")[0]
    assert hit["connector"] == "notion" and hit["url"] == "https://www.notion.so/8"


def test_nothing_is_indexed_without_a_map(conn, who, ws):
    api, set_access = ws
    set_access("")
    stats = SyncStats()
    run_notion(conn, api, stats)
    assert stats.added == 0 and readers(conn, who, "quokka-handbook") == set()
    assert any("CB_NOTION_ACCESS is empty" in n for n in stats.notes)


@pytest.mark.parametrize("rule", ["team:nosuchteam", "role:nosuchrole", "everyone, tema:people", "", "everybody"])
def test_bad_rule_grants_nobody(conn, who, ws, rule):
    api, set_access = ws
    set_access(f"{nid(1)} = {rule}")
    stats = SyncStats()
    run_notion(conn, api, stats)
    assert readers(conn, who, "quokka-handbook") == readers(conn, who, "quokka-benefits") == set()
    assert stats.added == 0


def test_map_and_page_changes_apply_on_resync(conn, who, ws):
    api, set_access = ws
    set_access(f"{nid(1)} = everyone")
    run_notion(conn, api, SyncStats())
    reads = api.body_reads
    set_access(f"{nid(1)} = team:engineering")                            # audience narrowed
    api.pages[nid(2)]["last_edited_time"] = "2026-12-02T00:00:00Z"        # page edited
    api.blocks[nid(2)] = [para("quokka-rewritten vision")]
    del api.pages[nid(5)]                                                 # page removed / unshared
    run_notion(conn, api, SyncStats())
    assert readers(conn, who, "quokka-handbook") == {"alice"}
    assert readers(conn, who, "quokka-rewritten") == {"alice"} and readers(conn, who, "quokka-benefits") == set()
    assert readers(conn, who, "quokka-nested") == set()
    assert api.body_reads == reads + 1                                    # only the edited page was re-read
    set_access("")                                                        # map removed: everything goes
    run_notion(conn, api, SyncStats())
    assert readers(conn, who, "quokka-handbook") == set()


def test_page_text():
    api = FakeNotion()
    page = {"id": "p", "properties": {
        "Name": {"type": "title", "title": rt("T")},
        "Status": {"type": "status", "status": {"name": "Live"}},
        "Tags": {"type": "multi_select", "multi_select": [{"name": "a"}, {"name": "b"}]},
        "Done": {"type": "checkbox", "checkbox": True},
        "Empty": {"type": "rich_text", "rich_text": []},
        "Rel": {"type": "relation", "relation": [{"id": "x"}]},
    }}
    api.blocks["p"] = [
        {"id": "h", "type": "heading_2", "heading_2": {"rich_text": rt("Setup")}},
        {"id": "t", "type": "to_do", "to_do": {"rich_text": rt("Rotate keys"), "checked": True}},
        {"id": "b", "type": "bulleted_list_item", "bulleted_list_item": {"rich_text": rt("Parent")}, "has_children": True},
        {"id": "c", "type": "code", "code": {"rich_text": rt("fleetctl status")}},
        {"id": "tb", "type": "table", "table": {}, "has_children": True},
        {"id": "cp", "type": "child_page", "child_page": {"title": "Secret subpage title"}},
        {"id": "im", "type": "image", "image": {"caption": rt("ignored")}},
    ]
    api.blocks["b"] = [{"id": "b1", "type": "paragraph", "paragraph": {"rich_text": rt("Child")}}]
    api.blocks["tb"] = [{"id": "r", "type": "table_row", "table_row": {"cells": [rt("Tier"), rt("SLA")]}}]
    text = notion.page_text(api, page)
    assert "Status: Live" in text and "Tags: a, b" in text and "Done: yes" in text
    assert "Empty" not in text and "Rel" not in text
    assert "## Setup" in text and "[x] Rotate keys" in text and "- Parent\n  Child" in text
    assert "fleetctl status" in text and "Tier | SLA" in text
    assert "Secret subpage" not in text


def test_norm_id():
    h = "0123456789abcdef0123456789abcdef"
    assert notion.norm_id(f"https://www.notion.so/acme/My-Page-{h}?v=fedcba9876543210fedcba9876543210") == h
    assert notion.norm_id("01234567-89ab-cdef-0123-456789abcdef") == h
    assert notion.norm_id(f"https://www.notion.so/Facade-{h}#abc") == h
    assert notion.norm_id("not an id") is None
