#!/usr/bin/env python3
"""
hyundai_kia_rlog_reader.py
==========================
unzstd 로 압축 해제한 rlog 파일을 CLI 인수로 받아
HyundaiCANReader(DBC 파서 + SIGNAL_ALIASES)로 디코딩합니다.

사용법
------
  python hyundai_kia_rlog_reader.py [옵션] <rlog파일> [<rlog파일> ...]

  옵션:
    --dbc  <파일>   DBC 파일 경로 (여러 번 지정 가능, 기본값: CONFIG 참조)
    --bus  <번호>   버스 필터: 0=CCAN, 1=MCAN, 2=ADAS (미지정 시 전체)
    --max  <개수>   파일당 상세 출력 최대 개수 (기본: 30)
    --no-summary    파일 처리 후 신호 요약 출력 생략

예시
----
  python hyundai_kia_rlog_reader.py rlog
  python hyundai_kia_rlog_reader.py --bus 0 --max 50 rlog1 rlog2
  python hyundai_kia_rlog_reader.py --dbc my.dbc rlog

필요 패키지
-----------
  pip install capnp
  pip install git+https://github.com/commaai/cereal.git
"""

from __future__ import annotations

import argparse
import os
import sys
import time

# ── hyundai_kia_dbc_reader.py 를 같은 디렉터리에서 import ──────────
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _SCRIPT_DIR)

try:
    from hyundai_kia_dbc_reader import HyundaiCANReader, SIGNAL_ALIASES
    print("[OK] hyundai_kia_dbc_reader 로드 성공")
except ImportError as e:
    print(f"[오류] hyundai_kia_dbc_reader.py 를 같은 폴더에 두세요: {e}")
    sys.exit(1)

# ══════════════════════════════════════════════════════════════
# CONFIG  ← --dbc 옵션 미지정 시 사용할 기본 DBC 파일 목록
# ══════════════════════════════════════════════════════════════
DEFAULT_DBC_FILES = [
    "hyundai_kia_generic.dbc",
    "hyundai_2015_ccan.dbc",
    "hyundai_2015_mcan.dbc",
    "hyundai_i30_2014.dbc",
    "hyundai_santafe_2007.dbc",
]
# ══════════════════════════════════════════════════════════════


# ──────────────────────────────────────────────────────────────
# DBC 파일 탐색
# ──────────────────────────────────────────────────────────────
def find_dbc_files(dbc_names: list[str]) -> list[str]:
    """이름/경로 목록으로 실제 존재하는 DBC 파일 절대경로 반환"""
    found = []
    for name in dbc_names:
        candidates = [name,
                      os.path.join(_SCRIPT_DIR, name),
                      os.path.join(".", name)]
        for path in candidates:
            if os.path.isfile(path):
                found.append(os.path.abspath(path))
                break
        else:
            print(f"  [경고] DBC 없음: {name}")
    return found


# ──────────────────────────────────────────────────────────────
# cereal rlog 읽기 (압축 해제된 바이너리)
# ──────────────────────────────────────────────────────────────
def _read_capnp_message(f) -> bytes | None:
    """
    Cap'n Proto 표준 framing 포맷으로 메시지 하나를 읽어 raw bytes 반환.

    포맷:
        [seg_count-1 : u32 LE]
        [seg0_word_count : u32 LE]
        ([segN_word_count : u32 LE] * (seg_count-1))
        [padding to 8-byte align]
        [segment data ...]

    commaai rlog(unzstd 압축 해제본)는 이 포맷을 사용한다.
    """
    import struct

    hdr0 = f.read(4)
    if len(hdr0) < 4:
        return None                         # 파일 끝

    seg_count = struct.unpack_from("<I", hdr0)[0] + 1

    # 나머지 세그먼트 크기 헤더 읽기
    rest_hdr = f.read(seg_count * 4)
    if len(rest_hdr) < seg_count * 4:
        return None

    seg_words = [struct.unpack_from("<I", rest_hdr, i * 4)[0]
                 for i in range(seg_count)]
    total_words = sum(seg_words)

    # 8바이트 정렬 패딩
    hdr_bytes = 4 + seg_count * 4          # 이미 읽은 헤더 크기
    pad = (8 - hdr_bytes % 8) % 8
    if pad:
        f.read(pad)

    # 데이터 읽기
    data = f.read(total_words * 8)
    if len(data) < total_words * 8:
        return None

    # pycapnp from_bytes()에 넘길 전체 메시지 = 헤더 + 패딩 + 데이터
    header = hdr0 + rest_hdr + b"\x00" * pad
    return header + data


def iter_can_frames(filepath: str, bus_filter: int | None = None):
    """
    unzstd로 풀어놓은 rlog 파일 → (logMonoTime_ns, addr, bus, data_bytes) 제너레이터

    commaai rlog 포맷: Cap'n Proto 표준 framing 메시지 스트림
        [seg_count-1 u32][seg_word_counts...][8바이트 정렬 패딩][데이터] 반복

    주의: cereal.messaging 은 ZMQ 소켓 의존성이 있으므로
          log 스키마(cereal.log)만 import한다.
    """
    try:
        from cereal import log as cereal_log
    except ImportError:
        print("[오류] cereal 패키지가 없습니다.")
        print("       ~/openpilot_sparse 를 PYTHONPATH에 추가하세요.")
        return

    if not os.path.isfile(filepath):
        print(f"  [오류] 파일 없음: {filepath}")
        return

    with open(filepath, "rb") as f:
        msg_no = 0
        while True:
            raw = _read_capnp_message(f)
            if raw is None:
                break                               # 파일 끝

            msg_no += 1

            # ── Cap'n Proto 역직렬화 + CAN 추출 ──────────────
            # from_bytes / from_bytes_packed 는 _GeneratorContextManager 를
            # 반환하므로 반드시 with 블록 안에서 데이터를 뽑아야 한다.
            frames_out: list[tuple[int, int, int, bytes]] = []

            def _try_parse(raw_bytes, packed=False):
                parser = (cereal_log.Event.from_bytes_packed
                          if packed else cereal_log.Event.from_bytes)
                try:
                    with parser(raw_bytes) as event:
                        if event.which() != "can":
                            return True          # 파싱은 성공, CAN 아님
                        ts = event.logMonoTime
                        for c in event.can:
                            if bus_filter is not None and c.src != bus_filter:
                                continue
                            frames_out.append((ts, c.address, c.src, bytes(c.dat)))
                    return True
                except Exception:
                    return False

            if not _try_parse(raw, packed=False):
                _try_parse(raw, packed=True)    # packed 포맷으로 재시도

            yield from frames_out


# ──────────────────────────────────────────────────────────────
# 파일 처리 (디코딩 + 출력)
# ──────────────────────────────────────────────────────────────
def process_file(filepath: str,
                 reader: HyundaiCANReader,
                 bus_filter: int | None,
                 max_print: int,
                 print_summary: bool,
                 file_no: int,
                 total_files: int):
    """압축 해제된 rlog 파일 하나를 읽어 디코딩·출력한다."""

    print(f"\n{'─'*64}")
    print(f"  [{file_no}/{total_files}] {filepath}")
    print(f"{'─'*64}")

    total_frames   = 0
    decoded_frames = 0              # DBC 매칭 프레임 수 (출력 여부 무관, 전체 집계)
    unknown_addrs  : set[int] = set()
    printed        = 0              # 실제 상세 출력한 프레임 수
    last_ts        = 0              # 배치 flush 용 마지막 타임스탬프

    # 파일 간 신호값 오염 방지: reset() 메서드가 있으면 호출
    if hasattr(reader, "reset"):
        reader.reset()

    BATCH_SIZE = 64
    batch: list[tuple[int, bytes, int]] = []    # (addr, dat, bus)

    t_start = time.monotonic()

    for ts, addr, bus, dat in iter_can_frames(filepath, bus_filter):
        total_frames += 1
        last_ts = ts
        batch.append((addr, dat, bus))

        # ── 배치 단위로 reader 내부 상태 갱신 (요약용) ───────
        if len(batch) >= BATCH_SIZE:
            reader.update(batch, nanos=ts)
            batch.clear()

        # ── DBC 매칭 여부 판단 ────────────────────────────────
        # 출력 한도(max_print)와 무관하게 항상 집계한다.
        msg_obj = reader._addr_index.get(addr)
        if msg_obj is None:
            unknown_addrs.add(addr)
            continue                            # DBC 미정의 → 다음 프레임

        decoded_frames += 1

        # ── 상세 출력 (max_print 개까지만) ────────────────────
        if printed >= max_print:
            continue

        sig_vals: dict[str, float] = {}
        for sname, sig in msg_obj.signals.items():
            try:
                sig_vals[sname] = sig.decode(dat)
            except Exception:
                pass

        if not sig_vals:
            continue

        ts_sec = ts / 1_000_000_000
        print(f"\n  [{ts_sec:12.3f}s]  0x{addr:03X}  bus={bus}  {dat.hex()}")
        print(f"    메시지: {msg_obj.name}")
        for sname, val in sig_vals.items():
            alias = next(
                (k for k, v in SIGNAL_ALIASES.items() if sname in v),
                None,
            )
            alias_str = f"  [{alias}]" if alias else ""
            print(f"      {sname:40s} = {val:14.4f}{alias_str}")
        printed += 1

    # ── 남은 배치 flush ───────────────────────────────────────
    if batch:
        reader.update(batch, nanos=last_ts)

    elapsed = time.monotonic() - t_start

    # ── 파일 처리 요약 ────────────────────────────────────────
    print(f"\n  ── 처리 완료 {'─'*44}")
    print(f"  처리 시간         : {elapsed:.2f}s")
    print(f"  총 CAN 프레임     : {total_frames:,}개")
    print(f"  DBC 매칭 프레임   : {decoded_frames:,}개  (상세 출력 {printed}개)")
    print(f"  DBC 미정의 addr   : {len(unknown_addrs)}개  "
          f"{sorted(f'0x{a:03X}' for a in unknown_addrs)[:15]}")

    # ── 누적 신호값 요약 ──────────────────────────────────────
    if print_summary:
        print()
        reader.print_status()


# ──────────────────────────────────────────────────────────────
# CLI 인수 파싱
# ──────────────────────────────────────────────────────────────
def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="unzstd로 푼 commaai rlog 파일을 DBC로 디코딩합니다.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
예시:
  python hyundai_kia_rlog_reader.py rlog
  python hyundai_kia_rlog_reader.py --bus 0 --max 50 rlog1 rlog2
  python hyundai_kia_rlog_reader.py --dbc hyundai_kia_generic.dbc rlog
        """,
    )
    p.add_argument(
        "rlog_files",
        metavar="rlog",
        nargs="+",
        help="압축 해제된 rlog 파일 경로 (여러 개 지정 가능)",
    )
    p.add_argument(
        "--dbc",
        metavar="DBC파일",
        action="append",
        dest="dbc_files",
        default=[],
        help="DBC 파일 경로 (여러 번 지정 가능; 미지정 시 기본 목록 사용)",
    )
    p.add_argument(
        "--bus",
        metavar="번호",
        type=int,
        default=None,
        help="버스 필터: 0=CCAN, 1=MCAN, 2=ADAS (미지정 시 전체)",
    )
    p.add_argument(
        "--max",
        metavar="개수",
        type=int,
        default=30,
        dest="max_print",
        help="파일당 상세 출력 최대 개수 (기본: 30)",
    )
    p.add_argument(
        "--no-summary",
        action="store_false",
        dest="print_summary",
        help="파일 처리 후 신호 요약 출력 생략",
    )
    return p.parse_args()


# ──────────────────────────────────────────────────────────────
# 메인
# ──────────────────────────────────────────────────────────────
def main():
    args = parse_args()

    # ── DBC 파일 결정 ─────────────────────────────────────────
    dbc_names = args.dbc_files if args.dbc_files else DEFAULT_DBC_FILES
    dbc_paths = find_dbc_files(dbc_names)
    if not dbc_paths:
        print("[오류] 사용 가능한 DBC 파일이 없습니다.")
        print("       --dbc 옵션으로 경로를 지정하거나 스크립트와 같은 폴더에 두세요.")
        sys.exit(1)

    # ── rlog 파일 존재 확인 ───────────────────────────────────
    rlog_files = args.rlog_files
    missing = [f for f in rlog_files if not os.path.isfile(f)]
    if missing:
        for m in missing:
            print(f"[오류] 파일 없음: {m}")
        sys.exit(1)

    # ── 헤더 출력 ─────────────────────────────────────────────
    print("=" * 64)
    print("  Hyundai/Kia rlog CAN 디코더")
    print(f"  DBC  : {[os.path.basename(p) for p in dbc_paths]}")
    print(f"  파일 : {len(rlog_files)}개")
    print(f"  버스 : {'전체' if args.bus is None else args.bus}")
    print(f"  상세 출력 상한 : 파일당 {args.max_print}개")
    print("=" * 64)

    # ── DBC 로드 ──────────────────────────────────────────────
    print("\n[DBC] 로드 중...")
    reader = HyundaiCANReader(dbc_paths, verbose=True)
    avail  = reader.list_available_signals()
    print(f"[DBC] 매핑된 별칭 {len(avail)}개: {avail}\n")

    # ── 파일별 처리 ───────────────────────────────────────────
    processed = 0
    for i, filepath in enumerate(rlog_files, 1):
        process_file(
            filepath      = filepath,
            reader        = reader,
            bus_filter    = args.bus,
            max_print     = args.max_print,
            print_summary = args.print_summary,
            file_no       = i,
            total_files   = len(rlog_files),
        )
        processed += 1

    # ── 최종 요약 ─────────────────────────────────────────────
    print(f"\n{'='*64}")
    print(f"  완료: {processed}/{len(rlog_files)}개 파일 처리")
    print(f"{'='*64}")


if __name__ == "__main__":
    main()
