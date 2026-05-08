from worker import _apply_text_cleanup


def test_removes_oceanofpdf_lines_and_inline_references():
    text = """
Chapter 1

OceanofPDF.com

The first real sentence.
This came from oceanofpdf.com but should be clean.
"""
    cleaned = _apply_text_cleanup(text)

    assert "OceanofPDF" not in cleaned
    assert "Chapter 1" in cleaned
    assert "The first real sentence." in cleaned
    assert "This came from but should be clean." in cleaned


def test_collapses_newline_before_closing_quotes():
    text = """Test 1: 'Zero Day
'

Test 2: ‘Zero Day
’

Test 3: "Zero Day
"

Hrm"""
    cleaned = _apply_text_cleanup(text)

    assert "Zero Day\n'" not in cleaned
    assert "Zero Day\n’" not in cleaned
    assert "Zero Day\n\"" not in cleaned
    assert "Test 1: 'Zero Day'" in cleaned
    assert "Test 2: ‘Zero Day’" in cleaned
    assert 'Test 3: "Zero Day"' in cleaned


def test_does_not_collapse_newline_before_opening_quote():
    text = """He stopped.
"This starts a new quote."
"""
    cleaned = _apply_text_cleanup(text)

    assert 'He stopped.\n"This starts a new quote."' in cleaned
