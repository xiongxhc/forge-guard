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
    assert find_line("@@ -0,0 +1,2 @@\n+a\x0cb\u2028c\n+d = 1\n", "d = 1") == 2
def test_file_header_is_not_code():
    assert find_line("--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+b\n", "++ b/x.py") is None
