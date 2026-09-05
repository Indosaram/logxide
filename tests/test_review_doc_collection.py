import runpy
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("name", ["README.md", "SECURITY.md"])
def test_root_document_codeblocks_are_collected(name):
    namespace = runpy.run_path(str(ROOT / "tests/test_doc_codeblocks.py"))
    expected = [code for _, _, code in namespace["_extract_codeblocks"](ROOT / name)]
    actual = [
        code
        for block_id, code in namespace["_collect_all_codeblocks"]()
        if block_id.split(":", 1)[0] == name
    ]
    assert expected
    assert actual == expected
