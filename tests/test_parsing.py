import pytest

from taxdome_tool import parsing as p


def test_split_folder_path():
    assert p.split_folder_path("Private/3. Tax/2025/1. PBC") == ["Private", "3. Tax", "2025", "1. PBC"]
    assert p.split_folder_path(" Private / 3. Tax/ ") == ["Private", "3. Tax"]
    assert p.split_folder_path(r"Private/A\/B") == ["Private", "A/B"]
    assert p.split_folder_path("") == []
    assert p.split_folder_path(None) == []


def _d(i, name, docs=0, dirs=0, access=None):
    return {"id": i, "name": name, "doc_count": docs, "dir_count": dirs, "client_access_right": access}


def _f(i, name, size=10):
    return {"id": i, "name": name, "file_size": size, "download_path": f"https://x/{i}"}


TOP = [_d(2, "Private", 4, 2, "forbidden"), _d(1, "Client uploaded documents", 1, 0, "read_write"),
       _d(3, "Firm docs shared with client", 0, 0, "read")]
CHILDREN = {2: [_d(21, "3. Tax", 2, 1), _d(20, "1. Scope and Notes", 1, 0)], 21: [_d(210, "2025", 2, 0)]}
DOCS = {1: [_f(100, "W2.pdf")], 2: [_f(101, "notes.txt")], 210: [_f(102, "b.xlsx"), _f(103, "a.pdf")],
        20: [_f(104, "Pricing.xlsx", 56324)]}


def tree():
    return p.assemble_tree(TOP, CHILDREN, DOCS)


def test_assemble_tree_order_paths_and_counts():
    t = tree()
    assert [n["name"] for n in t] == ["Client uploaded documents", "Firm docs shared with client", "Private"]
    private = t[2]
    assert private["docs"] == 4 and private["folders"] == 2 and private["client_access"] == "forbidden"
    # folders first (sorted), then documents (sorted)
    assert [c["name"] for c in private["children"]] == ["1. Scope and Notes", "3. Tax", "notes.txt"]
    y = p.resolve_path(t, "Private/3. Tax/2025")
    assert [c["name"] for c in y["children"]] == ["a.pdf", "b.xlsx"]
    doc = y["children"][0]
    assert doc == {"name": "a.pdf", "type": "document", "path": "Private/3. Tax/2025/a.pdf",
                   "folder": "Private/3. Tax/2025", "id": 103, "size": 10, "download_url": "https://x/103"}


def test_assemble_tree_folders_only():
    t = p.assemble_tree(TOP, CHILDREN, None)
    assert all(n["type"] == "folder" for n in p.iter_nodes(t))
    assert p.resolve_path(t, "Private/3. Tax")["docs"] == 2


def test_iter_documents_recurses():
    t = tree()
    names = sorted(d["name"] for d in p.iter_documents(p.resolve_path(t, "Private")))
    assert names == ["Pricing.xlsx", "a.pdf", "b.xlsx", "notes.txt"]


def test_safe_filename():
    assert p.safe_filename("a/b:c.pdf") == "a_b_c.pdf"
    assert p.safe_filename("..") == "_.."
    assert p.safe_filename(" Résumé  2025.pdf ") == "Résumé 2025.pdf"


def test_resolve_path_exact_case_and_prefix():
    t = tree()
    assert p.resolve_path(t, "Private/3. Tax/2025")["path"] == "Private/3. Tax/2025"
    assert p.resolve_path(t, "private/3. tax/2025")["path"] == "Private/3. Tax/2025"
    assert p.resolve_path(t, "Private/3./2025")["path"] == "Private/3. Tax/2025"  # unique prefix
    assert p.count_documents(p.resolve_path(t, "Private")) == 4


def test_resolve_path_reports_what_was_available():
    t = tree()
    with pytest.raises(KeyError) as e:
        p.resolve_path(t, "Private/4. Payroll")
    assert "3. Tax" in str(e.value)


def test_resolve_path_ambiguous_prefix():
    t = tree()
    assert p.resolve_path(t, "F")["name"] == "Firm docs shared with client"  # unique prefix is fine
    tree2 = p.assemble_tree([_d(1, "2024"), _d(2, "2025")], {})
    with pytest.raises(KeyError) as e:
        p.resolve_path(tree2, "202")
    assert "more than one" in str(e.value)


def test_resolve_path_does_not_match_documents():
    t = tree()
    with pytest.raises(KeyError):
        p.resolve_path(t, "Private/notes.txt")


def test_client_code_and_scoring():
    assert p.looks_like_client_code("TC1")
    assert p.looks_like_client_code("gr12")
    assert not p.looks_like_client_code("Jane")
    assert p.score_client("TC1", "Firm Test", "TC1") == 1.0
    assert p.score_client("jane", "Jane Sample", "GR1") > p.score_client("jane", "Paula Other", "GR2")
    assert p.score_client("sample jane", "Jane Sample", "GR1") >= 0.75


DIALOG = [
    {"name": "Client uploaded documents", "left": 900},
    {"name": "Firm docs shared with client", "left": 900},
    {"name": "Private", "left": 900},
    {"name": "3. Tax", "left": 924},
    {"name": "2024", "left": 948},
    {"name": "1. PBC", "left": 972},
    {"name": "2. Workpapers", "left": 972},
    {"name": "2025", "left": 948},
    {"name": "1. PBC", "left": 972},
    {"name": "Schedule A", "left": 996},
    {"name": "3. Deliverables", "left": 972},
    {"name": "4. Advisory", "left": 924},
]


def test_dialog_row_name():
    assert p.dialog_row_name("1. PBC\nSelected") == ("1. PBC", True)
    assert p.dialog_row_name(" Private ") == ("Private", False)
    assert p.dialog_row_name("") == ("", False)


def test_dialog_child_index_stays_inside_parent():
    priv = p.dialog_child_index(DIALOG, None, "Private")
    assert priv == 2
    tax = p.dialog_child_index(DIALOG, priv, "3. Tax")
    y2025 = p.dialog_child_index(DIALOG, tax, "2025")
    assert y2025 == 7
    pbc = p.dialog_child_index(DIALOG, y2025, "1. PBC")
    assert pbc == 8  # not row 5, the 2024 PBC
    assert p.dialog_child_index(DIALOG, p.dialog_child_index(DIALOG, tax, "2024"), "1. PBC") == 5


def test_dialog_child_index_direct_children_only():
    tax = 3
    # 'Schedule A' is a grandchild of 2025, not a child of 3. Tax
    assert p.dialog_child_index(DIALOG, tax, "Schedule A") is None
    assert p.dialog_child_index(DIALOG, None, "3. Tax") is None


def test_dialog_child_index_not_expanded_and_leaf():
    assert p.dialog_child_index(DIALOG, 0, "anything") is None  # collapsed folder
    assert p.dialog_child_index(DIALOG, 11, "x") is None  # last row
