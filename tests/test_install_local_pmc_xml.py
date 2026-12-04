"""scripts/install_local_pmc_xml.py: mirror lookup and XML checks."""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

_spec = spec_from_file_location(
    "install_local_pmc_xml",
    Path(__file__).resolve().parents[1] / "scripts" / "install_local_pmc_xml.py")
mod = module_from_spec(_spec)
_spec.loader.exec_module(mod)

XML = ('<article><front><article-meta><article-id pub-id-type="doi">10.1000/ABC</article-id>'
       '</article-meta></front><body><p>x</p></body></article>')


def test_mirror_article_picks_latest_version(tmp_path):
    shard = tmp_path / "PMC12" / "PMC1234"
    for v in (1, 2):
        (shard / f"PMC12345678.{v}").mkdir(parents=True)
    (shard / "PMC12345678.2.part-x").mkdir()          # in-flight write, ignored
    assert mod.mirror_article(tmp_path, "PMC12345678").name == "PMC12345678.2"
    assert mod.mirror_article(tmp_path, "PMC12345679") is None
    assert mod.mirror_article(tmp_path, "PMC99999999") is None


def test_check_xml(tmp_path):
    p = tmp_path / "a.xml"
    p.write_text(XML, encoding="utf-8")
    assert mod.check_xml(p, "10.1000/abc") is None
    assert "mismatch" in mod.check_xml(p, "10.1000/other")
    p.write_text(XML.replace("<body><p>x</p></body>", ""), encoding="utf-8")
    assert "no body" in mod.check_xml(p, "10.1000/abc")


def test_read_dois_requires_file(tmp_path):
    import pytest
    with pytest.raises(SystemExit):
        mod.read_dois(tmp_path / "missing.csv")
    f = tmp_path / "d.csv"
    f.write_text("doi\n10.1000/A\n10.1000/a\n", encoding="utf-8")
    assert mod.read_dois(f) == ["10.1000/a"]
