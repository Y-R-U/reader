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
