import pytest
from forgeguard.lines import find_line

DIFF = "@@ -10,3 +10,4 @@ class A\n context()\n-old()\n+first = 1\n+second = first\n tail()\n@@ -40,2 +41,2 @@\n-x\n+tail()\n end()\n"

def test_added_line_gives_its_new_number():       assert find_line(DIFF, "second = first") == 12
def test_spaces_around_the_quote_are_ignored():   assert find_line(DIFF, "   first = 1  ") == 11
def test_several_quoted_lines_match_in_order():   assert find_line(DIFF, "first = 1\nsecond = first") == 11
def test_added_line_wins_over_unchanged_line():   assert find_line(DIFF, "tail()") == 41
def test_quote_found_twice_gives_nothing():       assert find_line("@@ -1 +1,2 @@\n+a()\n+a()\n", "a()") is None
def test_removed_or_missing_line_gives_nothing(): assert find_line(DIFF, "old()") is None and find_line(DIFF, "nope") is None and find_line(DIFF, "") is None

def test_quote_may_carry_the_plus_of_the_diff():  assert find_line(DIFF, "+first = 1\n+second = first") == 11
def test_quote_may_mix_new_and_unchanged_lines(): assert find_line(DIFF, " context()\n+first = 1") == 10
def test_blank_lines_and_line_ends_do_not_matter():
    assert find_line("@@ -0,0 +1,4 @@\n+a = 1\r\n+\r\n+b = 2\r\n+c = 3\r\n\\ No newline at end of file", "a = 1\nb = 2") == 1
def test_form_feed_does_not_shift_the_numbers():
    assert find_line("@@ -0,0 +1,2 @@\n+a\x0cb\u2028c\n+done = 1\n", "done = 1") == 2
def test_file_header_is_not_code():
    assert find_line("--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+b\n", "++ b/x.py") is None

CODE = """@@ -10,12 +10,15 @@ class Orders
 void load(User user) {
-  if (user == null) return;
-  String name = user.getName();
+  String name = user.getProfile().getName(); // may be null
   audit.log(name);
+  return repository
+      .findAll(
+          PageRequest.of(0, size));
 }
 void save(User user) {
   if (user == null) return;
-  total = all - count(items);
+  total = all + count(items);
+  // before: store.write(user, true)
+  User copy = new User(user);
   audit.log(user);
 }
@@ -60,3 +63,4 @@ class Orders
 void close() {
+  superuser.closeAll(now);
   store.flush();
 }
"""

@pytest.mark.parametrize("quote, line", [
    ("user.getProfile().getName()", 11),                                     # a part of a line
    ("String name = user.getProfile().getName();", 11),                      # without its trailing comment
    ("String  name=user.getProfile( ).getName(); // may be null", 11),       # other spaces
    ("return repository.findAll(PageRequest.of(0, size));", 13),             # three lines written as one
    (".findAll(\nPageRequest.of(0, size)", 14),
    ("-  String name = user.getName();\n+  String name = user.getProfile().getName(); // may be null", 11),
    ("-  String name = user.getName();\n+  String name = user.getProfile().getName();", 11),
    ("+  total = all + count(items);", 19), ("all + count(items)", 19),
    ("total = all+count(items);\n// before: store.write(user, true)\nUser copy", 19),
    ("count(items)", 19),                                                    # 12 characters are enough
    ("audit.log(user);", 22)])
def test_quote_that_is_not_an_exact_line_still_finds_it(quote, line):
    assert find_line(CODE, quote) == line

@pytest.mark.parametrize("quote", [
    "if (user == null) return;", "-  if (user == null) return;", "if (user == null)",   # removed above, kept below
    "- count(items)", "-  total = all - count(items);", "all - count(items)",           # only in the old version
    "name = user", "getName()", "= new", "count(items",                  # too short to be sure
    "audit.log(name)",                                                   # a part of an unchanged line
    "} void close() {", "audit.log(user);\n}\nvoid close() {",          # over the end of a hunk
    "user.closeAll(now)", "user.closeAll(no",                            # inside a longer word
    "newUser(user);", "User copy = newUser(user)",                       # other words
    "store.write(user, true)",                                           # only a comment mentions it
    "String name = ...", "// ...", "+", "-", "+\n-", "```"])
def test_quote_that_could_mean_another_place_gives_nothing(quote):
    assert find_line(CODE, quote) is None

def test_moved_line_is_found_in_its_new_place():
    moved = "@@ -1,4 +1,4 @@\n-lock.acquire(name)\n a()\n b()\n+lock.acquire(name)\n c()\n"
    assert find_line(moved, "lock.acquire(name)") == 3 and find_line(moved, "lock.acquire(") is None

@pytest.mark.parametrize("other", [" x = user.getProfile().getName()\n", "-x = user.getProfile().getName()\n",
                                   "+x = user.getProfile().getName()\n", " user.getProfile().getName()\n"])
def test_part_of_a_line_that_stands_elsewhere_too_gives_nothing(other):
    diff = "@@ -1,3 +1,3 @@\n+y = user.getProfile().getName()\n a()\n" + other
    assert find_line(diff, "user.getProfile().getName()") is None

def test_part_that_was_in_the_replaced_line_too_is_found():
    assert find_line("@@ -4 +4 @@\n-return user.getName();\n+return user.getName().trim();\n", "user.getName()") == 4

@pytest.mark.parametrize("diff, quote", [
    # Removed at the end of one hunk, a part of the first line of the next.
    ("@@ -1,2 +1 @@\n a()\n-x = user.getName()\n@@ -30 +29 @@\n+y = user.getName() + 1\n", "user.getName()"),
    # The minus is the sign of the removed line, not the one in the new line.
    ("@@ -1,3 +1,3 @@\n-count(items)\n a()\n b()\n+total = all - count(items)\n", "-count(items)"),
    ("@@ -1,2 +1,2 @@\n a()\n-old_value\n+\n", "-old_value\n+")])           # replaced by an empty line
def test_removed_or_empty_line_does_not_link_to_a_new_one(diff, quote):
    assert find_line(diff, quote) is None

@pytest.mark.parametrize("quote, line", [
    ("}", None), ("+}", None), ("});", None), ("i++;", None), ("x1 {", None),      # any such line could be meant
    ("end", 6), ("a, bc", 7)])
def test_quote_needs_three_letters_or_digits(quote, line):
    assert find_line("@@ -0,0 +1,7 @@\n+}\n+});\n+i++;\n+x1 {\n+\n+end\n+a, bc\n", quote) == line
