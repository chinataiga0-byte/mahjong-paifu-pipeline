"""Tenhou .mjlog (gzip or plain XML) parser and strict rule/quality validator."""

from __future__ import annotations

import gzip
import math
import re
import urllib.parse
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass, field
from pathlib import Path

# Structural/non-incidental yaku IDs used to measure teyaku tendency.
# Includes: 七対子(22), 混全帯幺九(23), 一気通貫(24), 三色同順(25), 三色同刻(26),
# 対々和(28), 三暗刻(29), 小三元(30), 混老頭(31), 二盃口(32), 純全帯幺九(33),
# 混一色(34), 清一色(35), and structural yakuman(39..51).
TEYAKU_YAKU_IDS: frozenset[int] = frozenset(
    {22, 23, 24, 25, 26, 28, 29, 30, 31, 32, 33, 34, 35, *range(39, 52)}
)

_GZIP_MAGIC = b"\x1f\x8b"
_DISCARD_TAG_RE = re.compile(r"^([DEFG])\d+$")


class MjlogRejectError(ValueError):
    """Raised when a .mjlog fails XML parsing, rule filtering, or quality checks."""

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        self.detail = detail
        message = f"{reason}: {detail}" if detail else reason
        super().__init__(message)


@dataclass(frozen=True)
class GoRuleInfo:
    """Decoded <GO type="..." lobby="..."/> metadata."""

    raw_type: int
    lobby: int
    is_pvp: bool
    has_aka: bool
    has_kui: bool
    is_hanchan: bool
    is_sanma: bool
    num_players: int
    is_fast: bool
    table_tier: str

    def matches_target(self, allow_tokujou: bool = False) -> tuple[bool, str]:
        """Return (is_match, tier_or_reject_reason)."""
        if not self.is_pvp:
            return False, "rule_mismatch_cpu"
        if self.num_players != 4:
            return False, "rule_mismatch_sanma"
        if not self.is_hanchan:
            return False, "rule_mismatch_tonpuu"
        if not self.has_aka:
            return False, "rule_mismatch_no_aka"
        if not self.has_kui:
            return False, "rule_mismatch_no_kui"
        if self.lobby != 0:
            return False, "rule_mismatch_lobby"
        if self.table_tier == "houou":
            return True, "houou"
        if self.table_tier == "tokujou":
            if allow_tokujou:
                return True, "tokujou"
            return False, "table_tier_excluded"
        return False, "table_tier_excluded"


@dataclass(frozen=True)
class PlayerInfo:
    """Decoded player information from the initial <UN> element."""

    seat: int
    raw_name: str
    decoded_name: str
    dan: int
    rate: float


@dataclass(frozen=True)
class AgariEvent:
    """Single <AGARI> event inside a round (a round may contain multiple for double-ron)."""

    who: int
    from_who: int
    points: int
    yaku_ids: tuple[int, ...]
    is_tsumo: bool


@dataclass
class RoundRecord:
    """Per-round aggregated events for all 4 seats."""

    round_index: int
    furo_seats: set[int] = field(default_factory=set)
    riichi_seats: set[int] = field(default_factory=set)
    agari_list: list[AgariEvent] = field(default_factory=list)
    houjuu_seats: set[int] = field(default_factory=set)
    has_ryuukyoku: bool = False
    ryuukyoku_type: str = ""


@dataclass(frozen=True)
class ParsedGame:
    """Validated parsed game ready for archiving metadata and statistics."""

    log_id: str
    rule: GoRuleInfo
    players: tuple[PlayerInfo, ...]
    rounds: tuple[RoundRecord, ...]
    bye_count: int
    unrecovered_seats: int
    disconnected_rounds_per_seat: tuple[int, int, int, int]
    owari_scores: tuple[float, ...]
    match_time: str = ""


def parse_go_type(go_type: int, lobby: int = 0) -> GoRuleInfo:
    """Decode Tenhou 8-bit GO type bitfield.

    Bit flags:
      0x01: PvP (1=human, 0=CPU)
      0x02: No aka-dora (1=no aka, 0=aka enabled)
      0x04: No open tanyao / kuitan (1=nashi, 0=ari)
      0x08: Hanchan (1=hanchan/east-south, 0=tonpuu/east-only)
      0x10: Sanma (1=3-player, 0=4-player)
      0x20/0x80: Table tier (0xA0=houou, 0x20=tokujou, 0x80=joukyuu, 0x00=ippan)
      0x40: Fast table (1=fast)
    """
    tier_bits = go_type & 0xA0
    if tier_bits == 0xA0:
        table_tier = "houou"
    elif tier_bits == 0x20:
        table_tier = "tokujou"
    elif tier_bits == 0x80:
        table_tier = "joukyuu"
    else:
        table_tier = "ippan"

    is_sanma = bool(go_type & 0x10)
    return GoRuleInfo(
        raw_type=go_type,
        lobby=lobby,
        is_pvp=bool(go_type & 0x01),
        has_aka=not bool(go_type & 0x02),
        has_kui=not bool(go_type & 0x04),
        is_hanchan=bool(go_type & 0x08),
        is_sanma=is_sanma,
        num_players=3 if is_sanma else 4,
        is_fast=bool(go_type & 0x40),
        table_tier=table_tier,
    )


def decode_meld_type(m: int) -> str:
    """Decode meld type from Tenhou 16-bit <N m="..."> code."""
    from_who_rel = m & 0x3
    if m & 0x4:
        return "chi"
    if m & 0x8:
        return "pon"
    if m & 0x10:
        return "kakan"
    if (m & 0x1C) == 0:
        return "ankan" if from_who_rel == 0 else "daiminkan"
    return "unknown"


def is_open_meld(meld_type: str) -> bool:
    """Return True for open calls counted in furo rate (ankan is excluded)."""
    return meld_type in ("chi", "pon", "daiminkan", "kakan")


def _parse_int_attr(attrib: dict[str, str], key: str, context: str) -> int:
    raw = attrib.get(key)
    if raw is None:
        raise MjlogRejectError("missing_header", f"missing {key} in {context}")
    try:
        return int(raw)
    except ValueError as exc:
        raise MjlogRejectError("corrupt_xml", f"invalid integer {key}={raw!r} in {context}") from exc


def _parse_agari_event(attrib: dict[str, str]) -> AgariEvent:
    who = _parse_int_attr(attrib, "who", "AGARI")
    from_who = _parse_int_attr(attrib, "fromWho", "AGARI")
    if not (0 <= who <= 3 and 0 <= from_who <= 3):
        raise MjlogRejectError("corrupt_xml", f"AGARI seat out of range: who={who}, fromWho={from_who}")

    ten_raw = attrib.get("ten", "")
    ten_parts = ten_raw.split(",")
    if len(ten_parts) < 2:
        raise MjlogRejectError("corrupt_xml", f"invalid AGARI ten={ten_raw!r}")
    try:
        points = int(ten_parts[1])
    except ValueError as exc:
        raise MjlogRejectError("corrupt_xml", f"invalid AGARI points in ten={ten_raw!r}") from exc

    yaku_ids: list[int] = []
    yaku_raw = attrib.get("yaku", "").strip()
    if yaku_raw:
        parts = yaku_raw.split(",")
        if len(parts) % 2 != 0:
            raise MjlogRejectError("corrupt_xml", f"odd yaku token count: {yaku_raw!r}")
        try:
            for idx in range(0, len(parts), 2):
                yaku_id = int(parts[idx])
                han = int(parts[idx + 1])
                if han > 0:
                    yaku_ids.append(yaku_id)
        except ValueError as exc:
            raise MjlogRejectError("corrupt_xml", f"invalid yaku values: {yaku_raw!r}") from exc

    yakuman_raw = attrib.get("yakuman", "").strip()
    if yakuman_raw:
        try:
            for token in yakuman_raw.split(","):
                token = token.strip()
                if token:
                    yaku_ids.append(int(token))
        except ValueError as exc:
            raise MjlogRejectError("corrupt_xml", f"invalid yakuman values: {yakuman_raw!r}") from exc

    return AgariEvent(
        who=who,
        from_who=from_who,
        points=points,
        yaku_ids=tuple(yaku_ids),
        is_tsumo=(who == from_who),
    )


def _parse_owari(attrib: dict[str, str] | None) -> tuple[float, ...]:
    if not attrib:
        raise MjlogRejectError("truncated_game", "missing terminal element")
    owari_raw = attrib.get("owari", "").strip()
    if not owari_raw:
        raise MjlogRejectError("truncated_game", "missing owari attribute on final round")
    parts = owari_raw.split(",")
    if len(parts) != 8:
        raise MjlogRejectError("truncated_game", f"invalid owari length: {len(parts)}")
    try:
        values = tuple(float(x) for x in parts)
    except ValueError as exc:
        raise MjlogRejectError("truncated_game", f"non-numeric owari={owari_raw!r}") from exc
    if not all(math.isfinite(v) for v in values):
        raise MjlogRejectError("truncated_game", f"non-finite owari={owari_raw!r}")
    return values


def _decode_xml_bytes(source: bytes | str | Path) -> tuple[bytes, str]:
    inferred_log_id = ""
    if isinstance(source, Path):
        inferred_log_id = source.name
        for suffix in (".mjlog.gz", ".mjlog", ".xml.gz", ".xml"):
            if inferred_log_id.endswith(suffix):
                inferred_log_id = inferred_log_id[: -len(suffix)]
                break
        try:
            raw = source.read_bytes()
        except OSError as exc:
            raise MjlogRejectError("corrupt_xml", f"failed reading file: {exc}") from exc
    elif isinstance(source, bytes):
        raw = source
    elif isinstance(source, str):
        raw = source.encode("utf-8")
    else:
        raise TypeError(f"Unsupported mjlog source type: {type(source)!r}")

    if not raw:
        raise MjlogRejectError("corrupt_xml", "empty payload")

    if raw[:2] == _GZIP_MAGIC:
        try:
            raw = gzip.decompress(raw)
        except (OSError, EOFError, zlib.error) as exc:
            raise MjlogRejectError("corrupt_xml", f"gzip decompression failed: {exc}") from exc

    return raw, inferred_log_id


def parse_mjlog(
    source: bytes | str | Path,
    *,
    log_id: str = "",
    match_time: str = "",
    allow_tokujou: bool = False,
    max_bye_count: int = 20,
    max_disconnected_rounds: int = 3,
    max_disconnected_discards: int = 18,
) -> ParsedGame:
    """Parse and validate a Tenhou .mjlog (gzip or plain XML)."""
    xml_bytes, inferred_id = _decode_xml_bytes(source)
    resolved_log_id = log_id or inferred_id

    try:
        xml_text = xml_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise MjlogRejectError("corrupt_xml", f"invalid UTF-8: {exc}") from exc

    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise MjlogRejectError("corrupt_xml", f"XML parse error: {exc}") from exc

    if root.tag != "mjloggm":
        raise MjlogRejectError("corrupt_xml", f"unexpected root tag: {root.tag!r}")

    rule: GoRuleInfo | None = None
    players: tuple[PlayerInfo, ...] | None = None
    rounds: list[RoundRecord] = []
    current_round: RoundRecord | None = None
    current_round_has_end = False
    last_terminal_attrib: dict[str, str] | None = None

    disconnected_seats: set[int] = set()
    seats_offline_throughout_round: set[int] = set()
    disconnected_rounds_per_seat = [0, 0, 0, 0]
    disconnected_discards_per_seat = [0, 0, 0, 0]
    bye_count = 0

    for elem in root:
        tag = elem.tag
        attrib = elem.attrib

        if tag == "GO":
            go_type = _parse_int_attr(attrib, "type", "GO")
            lobby_raw = attrib.get("lobby", "0")
            try:
                lobby = int(lobby_raw)
            except ValueError as exc:
                raise MjlogRejectError("corrupt_xml", f"invalid GO lobby={lobby_raw!r}") from exc
            rule = parse_go_type(go_type, lobby=lobby)
            matched, reason = rule.matches_target(allow_tokujou=allow_tokujou)
            if not matched:
                raise MjlogRejectError(reason, f"type={go_type}, lobby={lobby}, tier={rule.table_tier}")

        elif tag == "UN":
            if players is None and "dan" in attrib:
                dan_parts = attrib.get("dan", "").split(",")
                rate_parts = attrib.get("rate", "").split(",")
                if len(dan_parts) != 4 or len(rate_parts) != 4:
                    raise MjlogRejectError("missing_header", "UN tag must contain 4 dan and 4 rate values")
                parsed_players: list[PlayerInfo] = []
                for seat in range(4):
                    raw_name = attrib.get(f"n{seat}")
                    if raw_name is None:
                        raise MjlogRejectError("missing_header", f"UN tag missing n{seat}")
                    decoded_name = urllib.parse.unquote(raw_name, encoding="utf-8")
                    if not decoded_name.strip():
                        raise MjlogRejectError("missing_header", f"empty player name at seat {seat}")
                    try:
                        dan_val = int(dan_parts[seat])
                        rate_val = float(rate_parts[seat])
                    except ValueError as exc:
                        raise MjlogRejectError("corrupt_xml", f"invalid dan/rate at seat {seat}") from exc
                    parsed_players.append(
                        PlayerInfo(
                            seat=seat,
                            raw_name=raw_name,
                            decoded_name=decoded_name,
                            dan=dan_val,
                            rate=rate_val,
                        )
                    )
                players = tuple(parsed_players)
            else:
                for seat in range(4):
                    if f"n{seat}" in attrib:
                        disconnected_seats.discard(seat)
                        seats_offline_throughout_round.discard(seat)

        elif tag == "BYE":
            who = _parse_int_attr(attrib, "who", "BYE")
            if 0 <= who <= 3:
                disconnected_seats.add(who)
                bye_count += 1

        elif tag == "INIT":
            if current_round is not None:
                if not current_round_has_end:
                    raise MjlogRejectError(
                        "truncated_game",
                        f"round {current_round.round_index} missing AGARI/RYUUKYOKU before next INIT",
                    )
                for seat in seats_offline_throughout_round:
                    disconnected_rounds_per_seat[seat] += 1
            seats_offline_throughout_round = set(disconnected_seats)
            current_round = RoundRecord(round_index=len(rounds))
            rounds.append(current_round)
            current_round_has_end = False

        elif tag == "N" and current_round is not None:
            who = _parse_int_attr(attrib, "who", "N")
            meld_code = _parse_int_attr(attrib, "m", "N")
            if 0 <= who <= 3 and is_open_meld(decode_meld_type(meld_code)):
                current_round.furo_seats.add(who)

        elif tag == "REACH" and current_round is not None:
            who = _parse_int_attr(attrib, "who", "REACH")
            step = _parse_int_attr(attrib, "step", "REACH")
            if 0 <= who <= 3 and step == 1:
                current_round.riichi_seats.add(who)

        elif tag == "AGARI" and current_round is not None:
            agari_event = _parse_agari_event(attrib)
            current_round.agari_list.append(agari_event)
            if not agari_event.is_tsumo:
                current_round.houjuu_seats.add(agari_event.from_who)
            current_round_has_end = True
            last_terminal_attrib = attrib

        elif tag == "RYUUKYOKU" and current_round is not None:
            current_round.has_ryuukyoku = True
            current_round.ryuukyoku_type = attrib.get("type", "")
            current_round_has_end = True
            last_terminal_attrib = attrib

        elif current_round is not None:
            dm = _DISCARD_TAG_RE.match(tag)
            if dm:
                seat = "DEFG".index(dm.group(1))
                if seat in disconnected_seats:
                    disconnected_discards_per_seat[seat] += 1

    if rule is None:
        raise MjlogRejectError("missing_header", "missing GO tag")
    if players is None:
        raise MjlogRejectError("missing_header", "missing initial UN tag with dan/rate")
    if not rounds:
        raise MjlogRejectError("truncated_game", "no INIT rounds found")
    if not current_round_has_end:
        raise MjlogRejectError("truncated_game", "final round missing AGARI/RYUUKYOKU")

    for seat in seats_offline_throughout_round:
        disconnected_rounds_per_seat[seat] += 1

    owari_scores = _parse_owari(last_terminal_attrib)

    total_rounds = len(rounds)
    unrecovered_seats = len(disconnected_seats)
    round_disconnect_limit = (
        max_disconnected_rounds
        if total_rounds >= max_disconnected_rounds
        else max(1, math.ceil(total_rounds * 0.5))
    )
    max_seat_disc_rounds = max(disconnected_rounds_per_seat)
    max_seat_disc_discards = max(disconnected_discards_per_seat)
    if (
        bye_count > max_bye_count
        or unrecovered_seats >= 2
        or (max_seat_disc_rounds > 0 and max_seat_disc_rounds >= round_disconnect_limit)
        or max_seat_disc_discards >= max_disconnected_discards
    ):
        raise MjlogRejectError(
            "excessive_disconnect",
            (
                f"bye_count={bye_count}, unrecovered={unrecovered_seats}, "
                f"max_seat_rounds={max_seat_disc_rounds}, max_seat_discards={max_seat_disc_discards}"
            ),
        )

    return ParsedGame(
        log_id=resolved_log_id,
        rule=rule,
        players=players,
        rounds=tuple(rounds),
        bye_count=bye_count,
        unrecovered_seats=unrecovered_seats,
        disconnected_rounds_per_seat=(
            disconnected_rounds_per_seat[0],
            disconnected_rounds_per_seat[1],
            disconnected_rounds_per_seat[2],
            disconnected_rounds_per_seat[3],
        ),
        owari_scores=owari_scores,
        match_time=match_time,
    )


def try_parse_mjlog(
    source: bytes | str | Path,
    *,
    log_id: str = "",
    match_time: str = "",
    allow_tokujou: bool = False,
    max_bye_count: int = 20,
    max_disconnected_rounds: int = 3,
    max_disconnected_discards: int = 18,
) -> tuple[ParsedGame | None, str | None]:
    """Non-raising wrapper around parse_mjlog returning (game, reject_reason)."""
    try:
        game = parse_mjlog(
            source,
            log_id=log_id,
            match_time=match_time,
            allow_tokujou=allow_tokujou,
            max_bye_count=max_bye_count,
            max_disconnected_rounds=max_disconnected_rounds,
            max_disconnected_discards=max_disconnected_discards,
        )
        return game, None
    except MjlogRejectError as exc:
        return None, exc.reason
