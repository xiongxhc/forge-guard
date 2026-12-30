import pytest
from forgeguard.checklists import checklist_for

def _headings(text):
    return [line for line in text.splitlines() if not line.startswith("- ") and line]

JAVA, TYPESCRIPT, SQL, PYTHON = "Java:", "TypeScript and React:", "SQL and mapper XML:", "Python:"

@pytest.mark.parametrize("path, heading", [
    ("src/main/java/User.java", JAVA),
    ("a.ts", TYPESCRIPT), ("a.tsx", TYPESCRIPT), ("a.js", TYPESCRIPT), ("a.jsx", TYPESCRIPT),
    ("a.mjs", TYPESCRIPT), ("a.vue", TYPESCRIPT),
    ("db/V1__init.sql", SQL), ("src/main/resources/mapper/UserMapper.xml", SQL), ("res/UserDAO.xml", SQL),
    ("app/main.py", PYTHON), ("APP/MAIN.PY", PYTHON)])
def test_path_gives_only_its_language(path, heading):
    assert _headings(checklist_for([path])) == [heading]

@pytest.mark.parametrize("path", ["pom.xml", "README.md", "", "a.json", "javascript", "mapper/notes.md", "x.pyc"])
def test_other_files_give_nothing(path):
    assert checklist_for([path]) == ""

def test_each_language_comes_once_and_in_a_fixed_order():
    text = checklist_for(iter(["b.py", "a.py", "q.sql", "x.ts", "A.java", "B.java", "README.md"]))
    assert _headings(text) == [JAVA, TYPESCRIPT, SQL, PYTHON]
    assert text.count("\n\n") == 3 and checklist_for(["a.py", "A.java"]) == checklist_for(["A.java", "a.py"])
