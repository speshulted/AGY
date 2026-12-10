"""FINRA's short-volume file carries fractional volumes; every such row must parse (review of Ted's code, 2026-12-10:
the 2026-12-09 file parsed 424 of 12,324 rows before the fix)."""
from src.ingest.finra_short import parse_finra_regsho_text

SAMPLE = (
    "Date|Symbol|ShortVolume|ShortExemptVolume|TotalVolume|Market\n"
    "20261209|A|306513.965665|1546|488754.103322|B,Q,N\n"
    "20261209|AA|571899.096081|3017|1145394.933950|B,Q,N\n"
    "20261209|ZZ|100|0|400|Q\n"
)


def test_fractional_volumes_parse() -> None:
    recs = parse_finra_regsho_text(SAMPLE)
    assert set(recs) == {"A", "AA", "ZZ"}
    assert recs["A"].short_vol_ratio == round(306513.965665 / 488754.103322, 4)
    assert recs["A"].total_volume == 488754 and recs["ZZ"].short_vol_ratio == 0.25


def test_a_mostly_unparseable_file_warns(capsys) -> None:
    bad = "Date|Symbol|ShortVolume|ShortExemptVolume|TotalVolume|Market\n" + "".join(
        f"20261209|T{i}|x|0|y|Q\n" for i in range(5))
    assert parse_finra_regsho_text(bad) == {}
    assert "5 of 5 rows did not parse" in capsys.readouterr().err


def test_rows_with_too_few_fields_also_warn(capsys) -> None:
    """Sol audit 2026-12-10 finding 4: a delimiter change leaves every row short of fields; that must warn too."""
    bad = "Date|Symbol|ShortVolume|ShortExemptVolume|TotalVolume|Market\n" + "".join(
        f"20261209,T{i},1,0,2,Q\n" for i in range(5))
    assert parse_finra_regsho_text(bad) == {}
    assert "5 of 5 rows did not parse" in capsys.readouterr().err


def test_the_row_count_trailer_alone_does_not_warn(capsys) -> None:
    rows = "".join(f"20261209|T{i}|100|0|400|Q\n" for i in range(20))
    assert len(parse_finra_regsho_text(SAMPLE + rows + "23\n")) == 23
    assert capsys.readouterr().err == ""
    # One malformed row in ten is exactly 10%: no warning, and the trailer must not tip it over.
    nine = "".join(f"20261209|U{i}|100|0|400|Q\n" for i in range(9))
    assert len(parse_finra_regsho_text("Date|Symbol|x|x|x|x\n" + nine + "bad,row\n" + "10\n")) == 9
    assert capsys.readouterr().err == ""
    assert capsys.readouterr().err == ""
