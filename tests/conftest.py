"""Shared helpers to synthesize mock Tenhou .mjlog XML/gzip payloads."""

from __future__ import annotations

import gzip
import urllib.parse


# Sample verified Tenhou 16-bit meld codes:
# chi: 5m6m7m from kamicha (bit 2 = 0x4, frm = 3) -> 14391
MELD_CHI = 14391
# pon: 8m from toimen (bit 3 = 0x8, frm = 2) -> 10794
MELD_PON = 10794
# kakan: 2p added to pon (bit 4 = 0x10, frm = 3) -> 15923
MELD_KAKAN = 15923
# daiminkan: 1m all 4 tiles from kamicha (bits 2..4 == 0, frm = 3) -> (0 << 8) | 3 = 3
MELD_DAIMINKAN = 3
# ankan: 1m all 4 tiles closed (bits 2..4 == 0, frm = 0) -> (0 << 8) | 0 = 0
MELD_ANKAN_1M = 0
# ankan: 2z all 4 tiles closed (kind=28 -> 28*4=112 -> 112 << 8 = 28672, frm=0)
MELD_ANKAN_2Z = 112 << 8


def make_round_xml(
    round_index: int = 0,
    *,
    events_xml: str = "",
    end_xml: str = '<RYUUKYOKU ba="0,0" sc="250,0,250,0,250,0,250,0"/>',
) -> str:
    return (
        f'<INIT seed="{round_index},0,0,0,0,0" ten="250,250,250,250" oya="{round_index % 4}" '
        f'hai0="0,1,2,3,4,5,6,7,8,9,10,11,12" hai1="16,17,18,19,20,21,22,23,24,25,26,27,28" '
        f'hai2="32,33,34,35,36,37,38,39,40,41,42,43,44" hai3="48,49,50,51,52,53,54,55,56,57,58,59,60"/>'
        f"{events_xml}"
        f"{end_xml}"
    )


def make_mjlog_xml(
    *,
    go_type: int = 169,
    lobby: int = 0,
    names: tuple[str, str, str, str] = ("Alice", "Bob", "Carol", "Dave"),
    dan: tuple[int, int, int, int] = (17, 16, 16, 18),
    rate: tuple[float, float, float, float] = (2100.5, 2050.0, 2010.2, 2200.8),
    pre_rounds_xml: str = "",
    rounds_xml: list[str] | None = None,
    include_owari: bool = True,
    owari: str = "350,45.0,250,5.0,200,-15.0,200,-35.0",
    url_encode_names: bool = True,
) -> str:
    enc_names = [urllib.parse.quote(n, safe="") if url_encode_names else n for n in names]
    dan_str = ",".join(str(d) for d in dan)
    rate_str = ",".join(str(r) for r in rate)

    if rounds_xml is None:
        end_attr = f' owari="{owari}"' if include_owari else ""
        rounds_xml = [
            make_round_xml(
                0,
                events_xml=f'<N who="0" m="{MELD_CHI}"/><REACH who="1" step="1"/>',
                end_xml=(
                    '<AGARI ba="0,0" who="1" fromWho="2" ten="30,3900,0" '
                    'yaku="1,1,7,1,54,1" sc="250,0,289,39,211,-39,250,0"/>'
                ),
            ),
            make_round_xml(
                1,
                events_xml=f'<N who="2" m="{MELD_PON}"/><N who="3" m="{MELD_ANKAN_1M}"/>',
                end_xml=(
                    f'<AGARI ba="0,0" who="2" fromWho="2" ten="40,8000,1" '
                    f'yaku="0,1,34,2,52,1" sc="210,-40,269,-20,291,80,230,-20"{end_attr}/>'
                ),
            ),
        ]
    elif include_owari and rounds_xml:
        last = rounds_xml[-1]
        if 'owari="' not in last and last.endswith("/>"):
            rounds_xml = [*rounds_xml[:-1], last[:-2] + f' owari="{owari}"/>']

    return (
        '<mjloggm ver="2.3">'
        '<SHUFFLE seed="mt19937ar-sha512-n288-base64,dummy" ref=""/>'
        f'<GO type="{go_type}" lobby="{lobby}"/>'
        f'<UN n0="{enc_names[0]}" n1="{enc_names[1]}" n2="{enc_names[2]}" n3="{enc_names[3]}" '
        f'dan="{dan_str}" rate="{rate_str}" sx="M,M,F,M"/>'
        '<TAIKYOKU oya="0"/>'
        f"{pre_rounds_xml}"
        f'{"".join(rounds_xml)}'
        "</mjloggm>"
    )


def gzip_bytes(xml_text: str) -> bytes:
    return gzip.compress(xml_text.encode("utf-8"), mtime=0)
