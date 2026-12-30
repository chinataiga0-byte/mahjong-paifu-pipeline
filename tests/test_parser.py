"""Tests for Tenhou .mjlog parser, GO rule filtering, melds, double-ron, and quality guards."""

from __future__ import annotations

import gzip
from pathlib import Path

import pytest

from paifu_collector.parser import (
    MjlogRejectError,
    decode_meld_type,
    is_open_meld,
    parse_go_type,
    parse_mjlog,
    try_parse_mjlog,
)

from conftest import (
    MELD_ANKAN_1M,
    MELD_ANKAN_2Z,
    MELD_CHI,
    MELD_DAIMINKAN,
    MELD_KAKAN,
    MELD_PON,
    gzip_bytes,
    make_mjlog_xml,
    make_round_xml,
)


def test_parse_plain_xml_and_gzip_equivalent(tmp_path: Path) -> None:
    xml = make_mjlog_xml(names=("山田%花子", "Test User", "雀士A", "雀士B"))
    gz = gzip_bytes(xml)
    gz_path = tmp_path / "2026122900gm-00a9-0000-abcdef01.mjlog"
    gz_path.write_bytes(gz)

    g_plain = parse_mjlog(xml, log_id="2026122900gm-00a9-0000-abcdef01")
    g_gz_bytes = parse_mjlog(gz, log_id="2026122900gm-00a9-0000-abcdef01")
    g_gz_path = parse_mjlog(gz_path)

    assert g_plain.log_id == g_gz_bytes.log_id == g_gz_path.log_id
    assert g_plain.rule == g_gz_bytes.rule == g_gz_path.rule
    assert [p.decoded_name for p in g_plain.players] == ["山田%花子", "Test User", "雀士A", "雀士B"]
    assert [p.decoded_name for p in g_gz_bytes.players] == [p.decoded_name for p in g_plain.players]
    assert [p.decoded_name for p in g_gz_path.players] == [p.decoded_name for p in g_plain.players]
    assert len(g_plain.rounds) == 2
    assert g_plain.owari_scores == (350.0, 45.0, 250.0, 5.0, 200.0, -15.0, 200.0, -35.0)


@pytest.mark.parametrize(
    ("go_type", "lobby", "allow_tokujou", "expected_ok", "expected_label"),
    [
        (169, 0, False, True, "houou"),      # 四鳳南喰赤
        (233, 0, False, True, "houou"),      # 四鳳南喰赤・速
        (41, 0, False, False, "table_tier_excluded"),  # 四特南喰赤 (default excluded)
        (41, 0, True, True, "tokujou"),      # 四特南喰赤 (allowed when flagged)
        (161, 0, False, False, "rule_mismatch_tonpuu"),  # 四鳳東喰赤
        (225, 0, False, False, "rule_mismatch_tonpuu"),  # 四鳳東喰赤・速
        (185, 0, False, False, "rule_mismatch_sanma"),   # 三鳳南喰赤
        (171, 0, False, False, "rule_mismatch_no_aka"),  # 四鳳南喰・赤なし
        (173, 0, False, False, "rule_mismatch_no_kui"),  # 四鳳南・喰なし
        (137, 0, True, False, "table_tier_excluded"),    # 四上南喰赤
        (9, 0, True, False, "table_tier_excluded"),      # 四般南喰赤
        (168, 0, True, False, "rule_mismatch_cpu"),      # CPU戦
        (169, 1001, False, False, "rule_mismatch_lobby"),  # 個室/大会ロビー
    ],
)
def test_go_type_rule_filtering(
    go_type: int,
    lobby: int,
    allow_tokujou: bool,
    expected_ok: bool,
    expected_label: str,
) -> None:
    info = parse_go_type(go_type, lobby=lobby)
    ok, label = info.matches_target(allow_tokujou=allow_tokujou)
    assert (ok, label) == (expected_ok, expected_label)

    xml = make_mjlog_xml(go_type=go_type, lobby=lobby)
    game, reason = try_parse_mjlog(xml, allow_tokujou=allow_tokujou)
    if expected_ok:
        assert game is not None
        assert reason is None
        assert game.rule.table_tier == expected_label
    else:
        assert game is None
        assert reason == expected_label


def test_meld_decoding_excludes_ankan_from_furo() -> None:
    assert decode_meld_type(MELD_CHI) == "chi"
    assert decode_meld_type(MELD_PON) == "pon"
    assert decode_meld_type(MELD_KAKAN) == "kakan"
    assert decode_meld_type(MELD_DAIMINKAN) == "daiminkan"
    assert decode_meld_type(MELD_ANKAN_1M) == "ankan"
    assert decode_meld_type(MELD_ANKAN_2Z) == "ankan"

    assert is_open_meld("chi") is True
    assert is_open_meld("pon") is True
    assert is_open_meld("kakan") is True
    assert is_open_meld("daiminkan") is True
    assert is_open_meld("ankan") is False

    round_xml = make_round_xml(
        0,
        events_xml=(
            f'<N who="0" m="{MELD_ANKAN_1M}"/>'
            f'<N who="0" m="{MELD_ANKAN_2Z}"/>'
            f'<N who="1" m="{MELD_CHI}"/>'
            f'<N who="2" m="{MELD_PON}"/>'
            f'<N who="2" m="{MELD_KAKAN}"/>'
            f'<N who="3" m="{MELD_DAIMINKAN}"/>'
        ),
    )
    game = parse_mjlog(make_mjlog_xml(rounds_xml=[round_xml]))
    # Seat 0 only called ankan -> NOT counted as furo!
    assert game.rounds[0].furo_seats == {1, 2, 3}


def test_double_ron_tsumo_and_ryuukyoku_houjuu() -> None:
    r0 = make_round_xml(
        0,
        end_xml=(
            '<AGARI ba="0,0" who="0" fromWho="2" ten="30,3900,0" yaku="8,1,52,2" sc="289,39,250,0,172,-78,289,39"/>'
            '<AGARI ba="0,0" who="3" fromWho="2" ten="30,3900,0" yaku="7,1,34,2" sc="289,0,250,0,172,0,289,0"/>'
        ),
    )
    r1 = make_round_xml(
        1,
        end_xml='<AGARI ba="0,0" who="1" fromWho="1" ten="30,2000,0" yaku="0,1,8,1" sc="284,-5,309,20,167,-5,279,-10"/>',
    )
    r2 = make_round_xml(
        2,
        end_xml='<RYUUKYOKU type="ron3" ba="0,0" sc="284,0,309,0,167,0,279,0"/>',
    )
    r3 = make_round_xml(
        3,
        end_xml='<RYUUKYOKU type="nm" ba="0,0" sc="244,-40,269,-40,287,120,239,-40"/>',
    )
    r4 = make_round_xml(
        4,
        end_xml='<RYUUKYOKU ba="0,0" sc="254,10,279,10,297,10,209,-30"/>',
    )

    game = parse_mjlog(make_mjlog_xml(rounds_xml=[r0, r1, r2, r3, r4]))
    # Double-ron: 2 agari events, but discarder seat 2 recorded ONCE in houjuu_seats
    assert len(game.rounds[0].agari_list) == 2
    assert game.rounds[0].houjuu_seats == {2}
    # Tsumo: 1 agari, 0 deal-in
    assert len(game.rounds[1].agari_list) == 1
    assert game.rounds[1].agari_list[0].is_tsumo is True
    assert game.rounds[1].houjuu_seats == set()
    # Ryuukyoku variants: 0 agari, 0 deal-in
    for idx in (2, 3, 4):
        assert game.rounds[idx].agari_list == []
        assert game.rounds[idx].houjuu_seats == set()
        assert game.rounds[idx].has_ryuukyoku is True


def test_corrupt_and_truncated_games_rejected() -> None:
    # Corrupt gzip
    with pytest.raises(MjlogRejectError) as exc1:
        parse_mjlog(b"\x1f\x8bnot-a-valid-gzip")
    assert exc1.value.reason == "corrupt_xml"

    # Malformed XML
    with pytest.raises(MjlogRejectError) as exc2:
        parse_mjlog("<mjloggm><GO type='169'")
    assert exc2.value.reason == "corrupt_xml"

    # Wrong root tag
    with pytest.raises(MjlogRejectError) as exc3:
        parse_mjlog("<other></other>")
    assert exc3.value.reason == "corrupt_xml"

    # Missing owari
    no_owari = make_mjlog_xml(include_owari=False)
    with pytest.raises(MjlogRejectError) as exc4:
        parse_mjlog(no_owari)
    assert exc4.value.reason == "truncated_game"

    # Unclosed round before next INIT
    unclosed = make_mjlog_xml(
        rounds_xml=[
            make_round_xml(0, end_xml=""),
            make_round_xml(1),
        ]
    )
    with pytest.raises(MjlogRejectError) as exc5:
        parse_mjlog(unclosed)
    assert exc5.value.reason == "truncated_game"

    # Missing header (no GO)
    with pytest.raises(MjlogRejectError) as exc6:
        parse_mjlog('<mjloggm ver="2.3"></mjloggm>')
    assert exc6.value.reason == "missing_header"

    # Empty gzip
    assert try_parse_mjlog(gzip.compress(b"")) == (None, "corrupt_xml")


def test_disconnect_filtering_rejects_extreme_but_allows_brief_reconnect() -> None:
    # 6 brief mobile BYE + discard + UN reconnect blips across a game -> accepted under default settings
    mobile_blips = [
        make_round_xml(0, events_xml='<BYE who="0"/><D10/><UN n0="Alice"/><BYE who="0"/><D11/><UN n0="Alice"/>'),
        make_round_xml(1, events_xml='<BYE who="0"/><D12/><UN n0="Alice"/><BYE who="0"/><D13/><UN n0="Alice"/>'),
        make_round_xml(2, events_xml='<BYE who="0"/><D14/><UN n0="Alice"/><BYE who="0"/><D15/><UN n0="Alice"/>'),
        make_round_xml(3),
    ]
    g_ok = parse_mjlog(make_mjlog_xml(rounds_xml=mobile_blips))
    assert g_ok.bye_count == 6
    assert g_ok.unrecovered_seats == 0

    # Explicit stricter max_bye_count still rejects
    with pytest.raises(MjlogRejectError) as exc_strict_bye:
        parse_mjlog(make_mjlog_xml(rounds_xml=mobile_blips), max_bye_count=3)
    assert exc_strict_bye.value.reason == "excessive_disconnect"

    # Default max_bye_count=20 rejects 21 BYE/UN cycles
    spam_events = "".join('<BYE who="0"/><UN n0="Alice"/>' for _ in range(21))
    with pytest.raises(MjlogRejectError) as exc_spam:
        parse_mjlog(make_mjlog_xml(rounds_xml=[make_round_xml(0, events_xml=spam_events)]))
    assert exc_spam.value.reason == "excessive_disconnect"

    # Real-world brief recovered lag (bye_count=3, unrecovered=0, 19 offline discards across rounds) -> accepted by default
    lag_19_rounds = [
        make_round_xml(0, events_xml='<BYE who="0"/>' + "".join(f"<D{i}/>" for i in range(10)) + '<UN n0="Alice"/>'),
        make_round_xml(1, events_xml='<BYE who="0"/>' + "".join(f"<D{i}/>" for i in range(5)) + '<UN n0="Alice"/>'),
        make_round_xml(2, events_xml='<BYE who="0"/>' + "".join(f"<D{i}/>" for i in range(4)) + '<UN n0="Alice"/>'),
        make_round_xml(3),
    ]
    g_lag19 = parse_mjlog(make_mjlog_xml(rounds_xml=lag_19_rounds))
    assert g_lag19.bye_count == 3
    assert g_lag19.unrecovered_seats == 0

    # Explicit stricter max_disconnected_discards=18 still rejects the 19-discard game
    with pytest.raises(MjlogRejectError) as exc_strict_disc:
        parse_mjlog(make_mjlog_xml(rounds_xml=lag_19_rounds), max_disconnected_discards=18)
    assert exc_strict_disc.value.reason == "excessive_disconnect"

    # 36+ auto-discards while offline -> rejected even within 1 round under default max_disconnected_discards=36
    auto_discards = "".join(f"<D{i}/>" for i in range(36))
    one_round_afk = [make_round_xml(0, events_xml=f'<BYE who="0"/>{auto_discards}<UN n0="Alice"/>')]
    with pytest.raises(MjlogRejectError) as exc_afk:
        parse_mjlog(make_mjlog_xml(rounds_xml=one_round_afk))
    assert exc_afk.value.reason == "excessive_disconnect"

    # Unrecovered disconnect lasting 3 full rounds -> rejected
    long_disc = [
        make_round_xml(0, events_xml='<BYE who="2"/>'),
        make_round_xml(1),
        make_round_xml(2),
        make_round_xml(3),
    ]
    with pytest.raises(MjlogRejectError) as exc_long:
        parse_mjlog(make_mjlog_xml(rounds_xml=long_disc))
    assert exc_long.value.reason == "excessive_disconnect"

    # Two unrecovered seats at game end -> rejected
    two_unrec = [
        make_round_xml(0),
        make_round_xml(1),
        make_round_xml(2, events_xml='<BYE who="0"/><BYE who="3"/>'),
    ]
    with pytest.raises(MjlogRejectError) as exc_two:
        parse_mjlog(make_mjlog_xml(rounds_xml=two_unrec))
    assert exc_two.value.reason == "excessive_disconnect"
