"""
Hyundai / Kia 범용 CAN 데이터 리더
====================================
임의의 Hyundai/Kia .dbc 파일을 런타임에 파싱하여 신호를 자동 탐색합니다.
특정 DBC에 종속되지 않으며, 신호가 존재하면 읽고 없으면 조용히 건너뜁니다.

지원 확인 DBC
  - hyundai_2015_ccan.dbc    (cCAN, 파워트레인/섀시/ADAS  113 메시지, 1128 신호)
  - hyundai_2015_mcan.dbc    (mCAN, 멀티미디어/클러스터   170 메시지, 1174 신호)
  - hyundai_i30_2014.dbc     (pCAN, i30 파워트레인/섀시    32 메시지,  390 신호)
  - hyundai_santafe_2007.dbc (구형 pCAN                     13 메시지,   41 신호)
  - hyundai_kia_generic.dbc  (통합 KIA/Hyundai 범용        ~200 메시지, 1269 신호)

변경 이력 (v2)
  - hyundai_kia_generic.dbc 지원 추가
  - SIGNAL_ALIASES 확장: FCEV 가속, EV/PHEV 신호, FCA/RSPA/BCA ADAS,
    AHB 하이빔, EPS(S_MDPS), LVR/ELECT_GEAR 변속기, Speed-Limit HMI,
    IMU 상태, mCAN 클러스터 신호 등
  - UniversalSimulator: generic/EV 프레임 추가
  - print_status(): ADAS/EV/AHB/BCA/RSPA 섹션 추가

사용법
  # 단일 DBC
  reader = HyundaiCANReader("hyundai_kia_generic.dbc")
  reader.update(frames)          # frames: [(addr, bytes, bus), ...]
  reader.print_status()

  # 여러 DBC (버스별)
  reader = HyundaiCANReader(["ccan.dbc", "mcan.dbc"], bus_map={0:0, 1:1})
  reader.update(frames)

  # DBC 디렉터리 자동 스캔
  reader = HyundaiCANReader.from_dir("./dbc")

opendbc CANParser API
  CANParser(dbc_path, [(msg_name, freq), ...], bus)
  parser.update([nanos, [(addr, dat, bus), ...]])
  parser.vl[address_int]["SIG_NAME"]
"""

from __future__ import annotations

import os
import re
import struct
import time
import math
import glob
from typing import Optional, Union

# ──────────────────────────────────────────────────────────────
# 1. opendbc import
# ──────────────────────────────────────────────────────────────
try:
    from opendbc.can.parser import CANParser
    from opendbc import DBC_PATH as _OPENDBC_DBC_PATH
    OPENDBC_AVAILABLE = True
    print("[OK] opendbc import 성공")
except ImportError:
    print("[경고] opendbc 미설치 — 시뮬레이션 모드 (pip install opendbc)")
    OPENDBC_AVAILABLE = False
    _OPENDBC_DBC_PATH = None

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))


# ══════════════════════════════════════════════════════════════
# 2. DBC 순수 Python 파서
#    opendbc 없이도 신호 목록 열람·시뮬레이션에 사용
# ══════════════════════════════════════════════════════════════
class DBCMessage:
    """DBC의 BO_ 블록 하나를 표현"""
    __slots__ = ("addr", "name", "dlc", "signals")

    def __init__(self, addr: int, name: str, dlc: int):
        self.addr    = addr
        self.name    = name
        self.dlc     = dlc
        self.signals: dict[str, "DBCSignal"] = {}


class DBCSignal:
    """DBC의 SG_ 라인 하나를 표현"""
    __slots__ = ("name", "start", "length", "little_endian",
                 "signed", "factor", "offset", "unit")

    def __init__(self, name, start, length, little_endian,
                 signed, factor, offset, unit):
        self.name          = name
        self.start         = start
        self.length        = length
        self.little_endian = little_endian   # True=@1, False=@0
        self.signed        = signed
        self.factor        = factor
        self.offset        = offset
        self.unit          = unit

    def decode(self, raw_bytes: bytes) -> float:
        """raw_bytes(8바이트)에서 물리값 계산"""
        if self.little_endian:
            # 리틀 엔디언 (Intel byte order)
            bit_val = int.from_bytes(raw_bytes, "little")
            raw = (bit_val >> self.start) & ((1 << self.length) - 1)
        else:
            # 빅 엔디언 (Motorola byte order) — 비트번호 변환
            start_byte = self.start // 8
            start_bit_in_byte = 7 - (self.start % 8)
            bits = ""
            bit_pos = start_byte * 8 + start_bit_in_byte
            remaining = self.length
            while remaining > 0:
                byte_idx = bit_pos // 8
                bit_in_byte = 7 - (bit_pos % 8)
                if byte_idx < len(raw_bytes):
                    bits += str((raw_bytes[byte_idx] >> bit_in_byte) & 1)
                remaining -= 1
                if remaining > 0:
                    if (bit_pos % 8) == 0:
                        bit_pos = ((bit_pos // 8) + 1) * 8 + 7
                    else:
                        bit_pos -= 1
            raw = int(bits, 2) if bits else 0

        if self.signed and raw >= (1 << (self.length - 1)):
            raw -= (1 << self.length)
        return raw * self.factor + self.offset


_SG_RE = re.compile(
    r'SG_ (\w+)\s*:\s*(\d+)\|(\d+)@([01])([+-])'
    r'\s*\(([^,]+),([^)]+)\)\s*\[[^\]]*\]\s*"([^"]*)"'
)

def parse_dbc_file(path: str) -> dict[str, DBCMessage]:
    """DBC 파일 → {msg_name: DBCMessage} 딕셔너리"""
    with open(path, encoding="utf-8", errors="replace") as f:
        content = f.read()

    messages: dict[str, DBCMessage] = {}
    for block in re.split(r'\n(?=BO_ )', content):
        m = re.match(r'BO_ (\d+) (\w+)\s*:\s*(\d+)', block)
        if not m:
            continue
        addr, name, dlc = int(m.group(1)), m.group(2), int(m.group(3))
        if addr >= 0xC000_0000:          # VECTOR__INDEPENDENT_SIG_MSG 제외
            continue
        msg = DBCMessage(addr, name, dlc)
        for sm in _SG_RE.finditer(block):
            sig = DBCSignal(
                name          = sm.group(1),
                start         = int(sm.group(2)),
                length        = int(sm.group(3)),
                little_endian = (sm.group(4) == "1"),
                signed        = (sm.group(5) == "-"),
                factor        = float(sm.group(6)),
                offset        = float(sm.group(7)),
                unit          = sm.group(8),
            )
            msg.signals[sig.name] = sig
        if msg.signals:
            messages[name] = msg
    return messages


# ══════════════════════════════════════════════════════════════
# 3. 신호 우선순위 테이블
#    여러 DBC에 같은 의미의 신호가 다른 이름으로 존재할 때
#    왼쪽에서 오른쪽으로 처음 발견된 이름을 사용합니다.
#
#    신규 DBC 추가 시 이 테이블만 확장하면 됩니다.
#    커버 DBC: ccan / mcan / i30 / santafe2007 / generic(KIA/HEV/EV)
# ══════════════════════════════════════════════════════════════
SIGNAL_ALIASES: dict[str, list[str]] = {
    # ── 차륜 속도 ──────────────────────────────────────────────
    "WHL_FL":         ["WHL_SPD_FL", "WHEEL_FL",
                       "FrontLeftWheelSpeed"],
    "WHL_FR":         ["WHL_SPD_FR", "WHEEL_FR",
                       "FrontRightWheelSpeed"],
    "WHL_RL":         ["WHL_SPD_RL", "WHEEL_RL",
                       "RearLeftWheelSpeed"],
    "WHL_RR":         ["WHL_SPD_RR", "WHEEL_RR",
                       "RearRightWheelSpeed"],

    # ── 엔진 / 파워트레인 ─────────────────────────────────────
    "RPM":            ["N", "RPM", "PID_0Ch"],
    "TPS":            ["TPS", "PV_AV_CAN", "FA_PV_CAN",
                       "ACCELPosition"],
    "VS":             ["VS", "VehicleSpeed", "SLD_VS",
                       "C_VehicleSpeed"],
    "ENGINE_TEMP":    ["TEMP_ENG", "ECT", "PID_05h"],
    "ENGINE_STATUS":  ["ENG_STAT", "CF_Ems_EngOperStat",
                       "C_Engine_Status"],
    "TORQUE":         ["TQI", "TQI_1", "Torque",
                       "TorqueRequestFast"],
    "TORQUE_REQ":     ["TQI_ACOR", "TorqueRequestSlow"],
    "FUEL_VOLT":      ["VB"],
    "AIR_TEMP":       ["CR_Ems_IndAirTemp", "IntAirTemp", "IAT"],
    "BOOST_PRESS":    ["CR_Ems_BstPre"],
    "OIL_TEMP":       ["CR_Ems_EngOilTemp"],
    "ECT_TEMP":       ["ECT"],
    "IGN_KEY":        ["SWI_IGK"],
    "ACCEL_PEDAL":    ["ACCELPosition", "Accel_Pedal_Pos",
                       "ACCELERATOR_PEDAL",
                       "PV_AV_CAN", "FA_PV_CAN"],
    "BRAKE_PEDAL":    ["Brake_Pedal_Pos"],

    # ── 조향 ───────────────────────────────────────────────────
    "STEER_ANGLE":    ["SAS_Angle", "CR_Mdps_StrAng",
                       "SteeringWheelPosition"],
    "STEER_SPEED":    ["SAS_Speed"],
    "STEER_TORQUE":   ["CR_Mdps_StrColTq", "CR_Mdps_DrvTq",
                       "CR_Esc_StrTqReq"],
    "STEER_OUT_TQ":   ["CR_Mdps_OutTq"],
    "MDPS_FAULT":     ["CF_Mdps_Def"],
    "MDPS_TOI":       ["CF_Mdps_ToiActive"],

    # ── 제동 / 섀시 ────────────────────────────────────────────
    "BRAKE_PRESS":    ["CYL_PRES"],
    "BRAKE_ACT":      ["BRAKE_ACT", "BrakeActive", "BrakeLight"],
    "ABS_ACTIVE":     ["ABS_ACT", "ABS_Active"],
    "ABS_FAULT":      ["ABS_DEF", "ABS_DIAG"],
    "TCS_ACTIVE":     ["TCS_CTL", "TCS_Active", "Pre_TCS_CTL"],
    "TCS_FAULT":      ["TCS_DEF"],
    "ESP_ACTIVE":     ["ESP_CTL", "ESP_Active"],
    "ESP_FAULT":      ["ESP_DEF"],
    "EPB_STATUS":     ["EPB_STATUS"],
    "EPB_FAULT":      ["EPB_FAIL", "EPB_F_LAMP"],

    # ── 가속도 / IMU ───────────────────────────────────────────
    "LAT_ACCEL":      ["LAT_ACCEL", "aBasis"],
    "LONG_ACCEL":     ["LONG_ACCEL"],
    "YAW_RATE":       ["YAW_RATE", "CR_Yrs_Yr"],
    "IMU_LAT_STAT":   ["CF_Yrs_LatAcStat"],
    "IMU_LONG_STAT":  ["CF_Yrs_LongAcStat"],

    # ── 변속기 ──────────────────────────────────────────────────
    "GEAR":           ["CUR_GR", "CF_Clu_InhibitD",
                       "CurrentGear", "CF_Lvr_GearInf",
                       "CF_Lvr_Gear", "CF_Clu_Gear",
                       "Elect_Gear_Shifter"],
    "GEAR_POS":       ["CF_Lvr_PosInf"],
    "TCU_SPEED":      ["VS_TCU"],

    # ── 클러스터 / IGN ─────────────────────────────────────────
    "CLU_SPEED":      ["CF_Clu_Vanz", "VS"],
    "CLU_ODO":        ["CF_Clu_Odometer"],
    "DTE":            ["CF_Clu_DTE", "Clu_DTE"],
    "LOW_FUEL":       ["CF_Clu_LowfuelWarn",
                       "CF_Clu_LowfuelWarning",
                       "CF_Clu_LowFuelWarnig"],
    "IGN_STATE":      ["CF_Gway_IGNSw", "CF_Clu_IGNSw",
                       "C_IGNSW", "SWI_IGK"],
    "PARKING_BRAKE":  ["CF_Gway_ParkBrakeSw",
                       "CF_Clu_ParkBrakeSw",
                       "C_ParkingBrakeSW",
                       "DATC_ParkingBrake"],
    "CRUISE_ACTIVE":  ["MainMode_ACC", "CRUISE_LAMP_M",
                       "CruiseActive"],
    "CRUISE_SPEED":   ["VSetDis"],
    "SPEED_LIMIT_CAM":["SpeedLim_Nav_Cam", "SpeedLim_Nav_Cam2"],
    "SPEED_LIMIT_NAV":["SpeedLim_Nav_Clu",
                       "SpeedLim_Nav_General"],

    # ── 안전벨트 / 도어 ────────────────────────────────────────
    "BELT_DRIVER":    ["CF_Gway_DrvSeatBeltSw",
                       "CF_Clu_DrvSeatBeltSw",
                       "CF_DriBkl_Stat"],
    "BELT_PASS":      ["CF_Gway_AstSeatBeltSw",
                       "CF_Clu_AstSeatBeltSw",
                       "CF_PasBkl_Stat"],
    "DOOR_DRIVER":    ["CF_Gway_DrvDrSw", "CF_Clu_DrvDrSw",
                       "C_DRVDoorStatus",
                       "BCM_Door_Dri_Status"],
    "DOOR_PASS":      ["C_ASTDoorStatus"],
    "DOOR_RL":        ["CF_Gway_RLDrSw", "C_RLDoorStatus"],
    "DOOR_RR":        ["CF_Gway_RRDrSw", "C_RRDoorStatus"],
    "TRUNK":          ["C_TrunkStatus"],
    "HOOD":           ["CF_Gway_HoodSw"],

    # ── 방향지시 / 조명 ────────────────────────────────────────
    "TURN_LEFT":      ["CF_Gway_TurnSigLh",
                       "CF_Clu_TurnSigLh",
                       "CF_Gway_TSigLHSw"],
    "TURN_RIGHT":     ["CF_Gway_TurnSigRh",
                       "CF_Clu_TurnSigRh",
                       "CF_Gway_TSigRHSw"],
    "HEAD_LOW":       ["CF_Gway_HeadLampLow",
                       "CF_Clu_HeadLampLow"],
    "HEAD_HIGH":      ["CF_Gway_HeadLampHigh",
                       "CF_Clu_HeadLampHigh"],
    "HAZARD":         ["CF_Gway_HazardSw",
                       "CF_Clu_HazardSW"],
    "WIPER_LOW":      ["CF_Gway_WiperLowSw"],
    "WIPER_HIGH":     ["CF_Gway_WiperHighSw"],
    "AHB_ACTIVE":     ["CF_Ahb_Act"],
    "AHB_FAULT":      ["CF_Ahb_Def", "CF_Ahb_Diag"],

    # ── 에어컨 / 공조 ──────────────────────────────────────────
    "OUT_TEMP":       ["CR_Fatc_OutTemp",
                       "CR_Fatc_OutTempSns",
                       "DATC_AmbientTemp_C"],
    "AC_ON":          ["CF_Fatc_AcnRqSwi", "DATC_AcDisp",
                       "CF_Clu_AcnRqSwi"],
    "BLOWER":         ["CF_Fatc_BlwrOn"],
    "DEFOG":          ["CF_Fatc_DefSw", "CF_Clu_DefoggerRly"],
    "DRIVER_TEMP":    ["DATC_DrTempDispC"],
    "PASS_TEMP":      ["DATC_PsTempDispC"],

    # ── ADAS / SCC ─────────────────────────────────────────────
    "ACC_MODE":       ["ACCMode"],
    "ACC_ACCEL":      ["aReqRaw"],
    "ACC_OBJ_DIST":   ["ACC_ObjDist"],
    "ACC_OBJ_SPD":    ["ACC_ObjRelSpd"],
    "LKAS_TORQUE":    ["CR_Lkas_StrToqReq"],
    "LKAS_ACTIVE":    ["CF_Lkas_ActToi"],
    "LKAS_LDW_MODE":  ["CF_Lkas_LdwsActivemode"],
    "LCA_LEFT":       ["CF_Lca_IndLeft"],
    "LCA_RIGHT":      ["CF_Lca_IndRight"],
    # FCA (Forward Collision Avoidance)
    "FCA_WARN":       ["CF_VSM_Warn"],
    "FCA_BRAKE_REQ":  ["CR_VSM_DecCmd"],
    "FCA_PREFILL":    ["CF_VSM_Prefill"],
    # BCA (Blind-spot Collision Avoidance)
    "BCA_STATE":      ["CF_BCA_State"],
    "BCA_WARN":       ["CF_BCA_Warning"],
    # RSPA (Remote Smart Parking Assist)
    "RSPA_STATE":     ["CF_RSPA_State"],
    "RSPA_ACTIVE":    ["CF_RSPA_Act"],
    # Front Radar
    "FRONT_RADAR_EQ": ["CF_FCA_Equip_Front_Radar"],

    # ── 타이어 압력 ────────────────────────────────────────────
    "TPMS_FL":        ["PRESSURE_FL"],
    "TPMS_FR":        ["PRESSURE_FR"],
    "TPMS_RL":        ["PRESSURE_RL"],
    "TPMS_RR":        ["PRESSURE_RR"],
    "TPMS_WARN":      ["TPMS_W_LAMP"],

    # ── 배터리 ─────────────────────────────────────────────────
    "BATT_VOLT":      ["VB", "BatteryVoltage"],

    # ── EV / PHEV / FCEV ───────────────────────────────────────
    "EV_EPB_REQ":     ["CF_Vcu_EpbRequest"],
    "EV_SBW_WARN":    ["CF_Vcu_SbwWarnMsg"],
    "LDC_VOLT":       ["CR_Ldc_ActVol_LS_V"],

    # ── mCAN 전용 ──────────────────────────────────────────────
    "CLU_ODO_M":      ["C_Odometer", "Clu_Odometer"],
    "GEAR_P":         ["C_InhibitP", "CF_Clu_InhibitP"],
    "GEAR_R":         ["C_InhibitR", "CF_Clu_InhibitR"],
    "GEAR_N":         ["C_InhibitN", "CF_Clu_InhibitN"],
    "GEAR_D":         ["C_InhibitD", "CF_Clu_InhibitD"],
    "ENGINE_STATUS_M":["C_Engine_Status"],
    "TAIL_LAMP":      ["C_TailLampActivity"],
    "AFC":            ["Clu_AFC"],
    "IFC":            ["Clu_IFC"],
}


# ══════════════════════════════════════════════════════════════
# 4. 범용 CAN 리더
# ══════════════════════════════════════════════════════════════
class HyundaiCANReader:
    """
    임의의 Hyundai/Kia DBC 파일을 런타임에 로드하여
    SIGNAL_ALIASES 테이블을 통해 신호를 자동 탐색합니다.

    파라미터
    --------
    dbc_paths : str 또는 list[str]
        DBC 파일 경로. 여러 개 지정 시 모두 로드합니다.
    bus : int
        기본 CAN 버스 번호 (단일 DBC 시).
    default_freq : int
        opendbc에 전달할 기본 주파수(Hz). 0 = 비주기.
    verbose : bool
        로드/탐색 결과를 상세 출력.
    """

    # ── 생성자 ────────────────────────────────────────────────
    def __init__(self,
                 dbc_paths: Union[str, list[str]],
                 bus: int = 0,
                 default_freq: int = 0,
                 verbose: bool = True):
        self._verbose     = verbose
        self._default_freq = default_freq

        # 경로 정규화
        if isinstance(dbc_paths, str):
            dbc_paths = [dbc_paths]
        self._dbc_paths = [self._resolve(p) for p in dbc_paths]

        # ── 순수 Python DBC 파싱 (모든 신호 인덱스 구축) ───────
        # sig_name → (msg_name, DBCMessage, DBCSignal)
        self._sig_index: dict[str, tuple[str, DBCMessage, DBCSignal]] = {}
        # addr  → DBCMessage
        self._addr_index: dict[int, DBCMessage] = {}
        self._all_messages: dict[str, DBCMessage] = {}

        for path in self._dbc_paths:
            msgs = parse_dbc_file(path)
            for mname, msg in msgs.items():
                self._all_messages[mname] = msg
                self._addr_index[msg.addr] = msg
                for sname, sig in msg.signals.items():
                    if sname not in self._sig_index:
                        self._sig_index[sname] = (mname, msg, sig)

        if self._verbose:
            print(f"[DBC] 로드: {[os.path.basename(p) for p in self._dbc_paths]}")
            print(f"      메시지 {len(self._all_messages)}개 / "
                  f"신호 {len(self._sig_index)}개")

        # ── 별칭 해석 ─────────────────────────────────────────
        # alias → (mname, DBCMessage, DBCSignal) 또는 None
        self._alias_map: dict[str, Optional[tuple]] = {}
        self._resolve_aliases()

        # ── 신호값 캐시 ───────────────────────────────────────
        # sig_name → float
        self._values: dict[str, float] = {}

        # ── opendbc CANParser 생성 ────────────────────────────
        self._parsers: list[tuple[CANParser, dict]] = []
        if OPENDBC_AVAILABLE:
            self._build_parsers(bus)

    # ── 클래스 메서드 ─────────────────────────────────────────
    @classmethod
    def from_dir(cls, directory: str = ".", pattern: str = "*.dbc",
                 bus: int = 0, verbose: bool = True) -> "HyundaiCANReader":
        """디렉터리에서 .dbc 파일을 자동 검색하여 생성"""
        paths = sorted(glob.glob(os.path.join(directory, pattern)))
        if not paths:
            raise FileNotFoundError(
                f"{directory} 에서 {pattern} 파일을 찾을 수 없습니다."
            )
        return cls(paths, bus=bus, verbose=verbose)

    # ── 내부 헬퍼 ─────────────────────────────────────────────
    @staticmethod
    def _resolve(path: str) -> str:
        if os.path.isabs(path) or os.path.isfile(path):
            return os.path.abspath(path)
        # 스크립트 디렉터리에서도 검색
        candidate = os.path.join(_SCRIPT_DIR, path)
        if os.path.isfile(candidate):
            return candidate
        raise FileNotFoundError(f"DBC 파일을 찾을 수 없습니다: {path}")

    def _resolve_aliases(self):
        found, missing = 0, 0
        for alias, candidates in SIGNAL_ALIASES.items():
            for cand in candidates:
                if cand in self._sig_index:
                    self._alias_map[alias] = self._sig_index[cand]
                    found += 1
                    break
            else:
                self._alias_map[alias] = None
                missing += 1
        if self._verbose:
            print(f"      별칭 매핑: {found}개 성공 / {missing}개 없음")

    def _build_parsers(self, bus: int):
        """DBC 파일별 CANParser 생성 (opendbc 0.2.x 새 API)"""
        for path in self._dbc_paths:
            msgs = parse_dbc_file(path)
            msg_list = [(name, float("nan")) for name in msgs]  # nan → ignore_alive=True (체크섬/카운터 무시)

            # 새 CANParser는 절대경로 or DBC_PATH 기준 이름 모두 수용
            # 절대경로를 우선 사용하되, DBC_PATH 복사본이 있으면 그쪽도 시도
            dbc_basename = os.path.basename(path)
            candidates = [path]  # 절대경로 우선
            if _OPENDBC_DBC_PATH:
                alt = os.path.join(_OPENDBC_DBC_PATH, dbc_basename)
                if os.path.isfile(alt):
                    candidates.append(alt)
                # 이름만(확장자 제거)도 시도 — opendbc가 DBC_PATH에서 자동 탐색
                candidates.append(dbc_basename.replace(".dbc", ""))

            parser = None
            last_err = None
            for dbc_ref in candidates:
                try:
                    parser = CANParser(dbc_ref, msg_list, bus)
                    break
                except Exception as e:
                    last_err = e

            if parser is None:
                print(f"[경고] CANParser 초기화 실패 ({dbc_basename}): {last_err}")
                continue

            # sig_name → addr 맵 구축 (vl은 addr/name 양쪽 키를 가짐)
            # 정수 키만 addr로 사용
            addr_map: dict[str, int] = {}
            for key in list(parser.vl.keys()):
                if isinstance(key, int):
                    for sname in parser.vl[key]:
                        addr_map[sname] = key
            self._parsers.append((parser, addr_map))
            if self._verbose:
                print(f"[OK] CANParser: {dbc_basename} "
                      f"({len(msg_list)}메시지, bus={bus})")

    # ── 공개 API ──────────────────────────────────────────────
    def update(self, frames: list, nanos: int = 0) -> bool:
        """
        CAN 프레임 파싱 및 신호값 갱신.

        Parameters
        ----------
        frames : [(addr_int, data_bytes, bus_int), ...]
        nanos  : 타임스탬프(ns). 0이면 monotonic_ns() 자동 사용.
        """
        if nanos == 0:
            nanos = time.monotonic_ns()

        ok = False
        if OPENDBC_AVAILABLE and self._parsers:
            for parser, addr_map in self._parsers:
                try:
                    # 새 API: update([[nanos, frames]]) — 2중 리스트
                    parser.update([[nanos, frames]])
                    # message_states 순회 후 vl[addr]을 매번 직접 조회
                    for addr, state in parser.message_states.items():
                        if not state.vals:
                            continue
                        for i, sig in enumerate(state.signals):
                            try:
                                self._values[sig.name] = state.vals[i]
                            except (IndexError, Exception):
                                pass
                    ok = True
                except Exception as e:
                    print(f"[오류] CANParser.update: {e}")
        else:
            # 순수 Python 디코더 폴백
            for addr, data, _bus in frames:
                msg = self._addr_index.get(addr)
                if msg is None:
                    continue
                for sname, sig in msg.signals.items():
                    try:
                        self._values[sname] = sig.decode(data)
                    except Exception:
                        pass
            ok = True
        return ok

    def get(self, alias_or_sig: str, default: float = 0.0) -> float:
        """
        별칭(SIGNAL_ALIASES 키) 또는 원시 신호 이름으로 값 조회.
        신호가 없으면 default 반환.
        """
        # 별칭 우선
        if alias_or_sig in self._alias_map:
            entry = self._alias_map[alias_or_sig]
            if entry is None:
                return default
            sname = entry[2].name
        else:
            sname = alias_or_sig

        return float(self._values.get(sname, default))

    def has(self, alias_or_sig: str) -> bool:
        """이 DBC에 해당 별칭/신호가 존재하는지 확인"""
        if alias_or_sig in self._alias_map:
            return self._alias_map[alias_or_sig] is not None
        return alias_or_sig in self._sig_index

    def get_raw(self, sig_name: str, default: float = 0.0) -> float:
        """원시 신호 이름으로 직접 조회 (별칭 미적용)"""
        return float(self._values.get(sig_name, default))

    # ── 계산 프로퍼티 ─────────────────────────────────────────
    @property
    def wheel_speed_avg(self) -> float:
        """4륜 평균 속도 km/h (가용한 바퀴만 평균)"""
        vals = [self.get(a) for a in ("WHL_FL","WHL_FR","WHL_RL","WHL_RR")
                if self.has(a)]
        return sum(vals)/len(vals) if vals else 0.0

    @property
    def vehicle_speed(self) -> float:
        """최선의 차속: 4륜 평균 → VS → CLU_SPEED 순"""
        if any(self.has(a) for a in ("WHL_FL","WHL_FR")):
            return self.wheel_speed_avg
        if self.has("VS"):
            return self.get("VS")
        return self.get("CLU_SPEED")

    @property
    def rpm(self) -> float:
        return self.get("RPM")

    @property
    def steering_angle(self) -> float:
        """조향각 — SAS는 부호있음 16비트(ccan/i30), 구형은 raw-600"""
        return self.get("STEER_ANGLE")

    @property
    def gear(self) -> str:
        """기어 위치 문자열"""
        # ccan/i30/generic: TCU CUR_GR 또는 LVR Gear
        if self.has("GEAR"):
            raw = int(self.get("GEAR"))
            # ELECT_GEAR_SHIFTER 범위(0~7)
            elect = {0:"P", 1:"R", 2:"N", 3:"D", 4:"M", 5:"S"}
            # TCU CUR_GR 범위
            tcu = {0:"N", 1:"1st", 2:"2nd", 3:"3rd", 4:"4th",
                   5:"5th", 6:"6th", 7:"7th", 8:"8th", 14:"R", 15:"P"}
            # 값 범위로 구분 (Elect_Gear_Shifter ≤ 7)
            if raw in elect and raw <= 7:
                return elect[raw]
            if raw in tcu:
                return tcu[raw]
        # mCAN 인히빗 플래그
        for g, alias in [("P","GEAR_P"), ("R","GEAR_R"),
                          ("N","GEAR_N"), ("D","GEAR_D")]:
            if self.get(alias):
                return g
        # LVR 위치 정보
        if self.has("GEAR_POS"):
            lv = {0:"P", 1:"R", 2:"N", 3:"D", 4:"M", 8:"S"}
            return lv.get(int(self.get("GEAR_POS")), "?")
        return "?"

    @property
    def ign_state(self) -> str:
        v = int(self.get("IGN_STATE"))
        return {0:"OFF", 1:"ACC", 2:"ON", 3:"START"}.get(v, str(v))

    @property
    def engine_temp(self) -> float:
        return self.get("ENGINE_TEMP")

    @property
    def tps(self) -> float:
        return self.get("TPS")

    @property
    def ambient_temp(self) -> float:
        return self.get("OUT_TEMP")

    # ── 진단 정보 ─────────────────────────────────────────────
    def list_available_signals(self) -> list[str]:
        """이 DBC에 실제로 존재하는 별칭 목록"""
        return sorted(a for a, v in self._alias_map.items() if v is not None)

    def list_all_signals(self) -> list[str]:
        """DBC의 전체 원시 신호 이름 목록 (정렬)"""
        return sorted(self._sig_index.keys())

    def list_messages(self) -> list[tuple[int, str, int]]:
        """[(addr, msg_name, n_signals), ...] 목록"""
        return sorted(
            [(m.addr, n, len(m.signals)) for n, m in self._all_messages.items()],
            key=lambda x: x[0]
        )

    def dump_dbc_info(self):
        """DBC 구조 요약 출력"""
        print(f"\n{'─'*64}")
        print(f"  DBC 구조 요약")
        print(f"{'─'*64}")
        for addr, name, nsig in self.list_messages():
            print(f"  0x{addr:03X} ({addr:4d})  {name:35s}  {nsig:3d}개 신호")
        print(f"{'─'*64}")
        print(f"  합계: {len(self._all_messages)}개 메시지, "
              f"{len(self._sig_index)}개 신호\n")

    # ── 상태 출력 ─────────────────────────────────────────────
    def print_status(self):
        def _row(label, alias, fmt="{:.2f}", unit="", bool_map=None):
            if not self.has(alias):
                return
            v = self.get(alias)
            if bool_map:
                val_str = bool_map.get(int(v), str(int(v)))
            else:
                val_str = fmt.format(v)
            if unit:
                val_str += f"  {unit}"
            print(f"  {label:20s}: {val_str}")

        def _bool(label, alias, true_str="ON", false_str="OFF"):
            if not self.has(alias):
                return
            v = bool(int(self.get(alias)))
            print(f"  {label:20s}: {true_str if v else false_str}")

        print("=" * 64)
        print("  Hyundai/Kia CAN 상태")
        print("=" * 64)

        # ── 파워트레인 ────────────────────────────────────────
        if any(self.has(a) for a in ("WHL_FL","VS","CLU_SPEED")):
            print(f"  {'차속(평균)':20s}: {self.vehicle_speed:7.2f}  km/h")
        for alias, lbl in [("WHL_FL","WHL FL"), ("WHL_FR","WHL FR"),
                             ("WHL_RL","WHL RL"), ("WHL_RR","WHL RR")]:
            _row(lbl, alias, "{:.2f}", "km/h")
        _row("RPM",             "RPM",          "{:.0f}", "rpm")
        _row("TPS",             "TPS",           "{:.1f}", "%")
        _row("가속페달",         "ACCEL_PEDAL",   "{:.1f}", "%")
        _row("브레이크페달",     "BRAKE_PEDAL",   "{:.1f}", "%")
        _row("토크",             "TORQUE",        "{:.1f}", "%")
        _row("엔진온도",         "ENGINE_TEMP",   "{:.1f}", "℃")
        _row("외기온도",         "OUT_TEMP",      "{:.1f}", "℃")
        _row("배터리전압",       "BATT_VOLT",     "{:.2f}", "V")
        _row("흡기온도",         "AIR_TEMP",      "{:.1f}", "℃")

        # ── 조향 ─────────────────────────────────────────────
        print()
        _row("조향각",           "STEER_ANGLE",   "{:.1f}", "°")
        _row("조향속도",         "STEER_SPEED",   "{:.1f}", "°/s")
        _row("조향토크",         "STEER_TORQUE",  "{:.2f}", "Nm")
        _row("출력토크",         "STEER_OUT_TQ",  "{:.2f}", "")
        _bool("MDPS 고장",       "MDPS_FAULT",    "고장", "정상")

        # ── 제동 / 섀시 ────────────────────────────────────────
        print()
        _row("제동압",           "BRAKE_PRESS",   "{:.1f}", "bar")
        _bool("브레이크",        "BRAKE_ACT")
        _bool("ABS",             "ABS_ACTIVE")
        _bool("TCS",             "TCS_ACTIVE")
        _bool("ESP",             "ESP_ACTIVE")
        _row("EPB",              "EPB_STATUS",    "{:.0f}")

        # ── IMU ──────────────────────────────────────────────
        print()
        _row("횡가속도",         "LAT_ACCEL",     "{:.3f}", "m/s²")
        _row("종가속도",         "LONG_ACCEL",    "{:.3f}", "m/s²")
        _row("요레이트",         "YAW_RATE",      "{:.3f}", "°/s")

        # ── 변속 / 클러스터 ───────────────────────────────────
        print()
        print(f"  {'기어':20s}: {self.gear}")
        print(f"  {'IGN':20s}: {self.ign_state}")
        _bool("주차브레이크",    "PARKING_BRAKE", "체결", "해제")
        _row("누적거리",         "CLU_ODO",       "{:.0f}", "km")
        _row("주행가능거리",     "DTE",           "{:.0f}", "km")
        _bool("연료경고",        "LOW_FUEL",      "경고", "정상")
        _bool("크루즈",          "CRUISE_ACTIVE")
        _row("크루즈속도",       "CRUISE_SPEED",  "{:.0f}", "km/h")
        _row("속도제한(카메라)", "SPEED_LIMIT_CAM","{:.0f}", "km/h")
        _row("속도제한(내비)",   "SPEED_LIMIT_NAV","{:.0f}", "km/h")

        # ── ADAS ─────────────────────────────────────────────
        if any(self.has(a) for a in ("ACC_MODE","FCA_WARN","LKAS_ACTIVE",
                                      "BCA_STATE","RSPA_STATE","AHB_ACTIVE")):
            print()
            print("  ─── ADAS ─────────────────────────────────")
            if self.has("ACC_MODE"):
                acc_map = {0:"OFF", 1:"ON", 2:"FOLLOW", 3:"BRAKE"}
                print(f"  {'ACC 모드':20s}: "
                      f"{acc_map.get(int(self.get('ACC_MODE')),'?')}")
                _row("ACC 거리",      "ACC_OBJ_DIST",  "{:.1f}", "m")
                _row("ACC 상대속도",  "ACC_OBJ_SPD",   "{:.1f}", "m/s")
                _row("ACC 감속요구",  "ACC_ACCEL",     "{:.2f}", "m/s²")
            _bool("LKAS",            "LKAS_ACTIVE")
            _bool("LKAS LDW",        "LKAS_LDW_MODE")
            _bool("LCA 좌",          "LCA_LEFT",      "경고", "")
            _bool("LCA 우",          "LCA_RIGHT",     "경고", "")
            _bool("FCA 경고",        "FCA_WARN",      "경고", "")
            _bool("FCA 제동",        "FCA_BRAKE_REQ", "작동", "")
            _bool("BCA 상태",        "BCA_STATE")
            _bool("BCA 경고",        "BCA_WARN",      "경고", "")
            _bool("RSPA 활성",       "RSPA_ACTIVE")
            _bool("AHB 활성",        "AHB_ACTIVE")
            _bool("AHB 고장",        "AHB_FAULT",     "고장", "정상")
            _bool("전방레이더",      "FRONT_RADAR_EQ", "장착", "미장착")

        # ── 에어컨 ────────────────────────────────────────────
        if any(self.has(a) for a in ("AC_ON","OUT_TEMP","DRIVER_TEMP")):
            print()
            _bool("에어컨",          "AC_ON")
            _row("운전석온도",       "DRIVER_TEMP",   "{:.1f}", "℃")
            _row("동승석온도",       "PASS_TEMP",     "{:.1f}", "℃")

        # ── 안전벨트 / 도어 ────────────────────────────────────
        print()
        _bool("운전석벨트",      "BELT_DRIVER",   "착용", "미착용")
        _bool("동승석벨트",      "BELT_PASS",     "착용", "미착용")
        _bool("운전석도어",      "DOOR_DRIVER",   "열림", "닫힘")
        _bool("동승석도어",      "DOOR_PASS",     "열림", "닫힘")

        # ── 타이어압력 ────────────────────────────────────────
        if self.has("TPMS_FL"):
            print()
            print(f"  {'타이어압력':20s}: "
                  f"FL={self.get('TPMS_FL'):.0f}  "
                  f"FR={self.get('TPMS_FR'):.0f}  "
                  f"RL={self.get('TPMS_RL'):.0f}  "
                  f"RR={self.get('TPMS_RR'):.0f}")
            _bool("TPMS 경고",       "TPMS_WARN",     "경고", "정상")

        # ── EV / PHEV ─────────────────────────────────────────
        if any(self.has(a) for a in ("EV_EPB_REQ","LDC_VOLT")):
            print()
            print("  ─── EV/PHEV ──────────────────────────────")
            _bool("EPB 요청(EV)",   "EV_EPB_REQ")
            _row("LDC 출력전압",    "LDC_VOLT",      "{:.1f}", "V")

        print("=" * 64)


# ══════════════════════════════════════════════════════════════
# 5. 시뮬레이터 (opendbc 없을 때 & 테스트용)
#    5개 DBC를 모두 커버하는 프레임 생성
# ══════════════════════════════════════════════════════════════
class UniversalSimulator:
    """
    5개 DBC 공통 핵심 신호 + generic(EV/ADAS) 신호를 포함하는
    시뮬 프레임 생성기.
    실제 장치 없이 HyundaiCANReader 동작을 검증합니다.
    """

    def __init__(self):
        self._t     = 0.0
        self._speed = 0.0   # km/h
        self._rpm   = 800.0
        self._steer = 0.0   # deg
        self._tps   = 0.0   # %
        self._gear  = 3     # D

    def tick(self, dt: float = 0.5):
        self._t += dt
        if   self._t < 5:
            self._speed = min(80.0, self._speed + 4.0)
        elif self._t < 15:
            self._speed = 80.0
        else:
            self._speed = max(0.0, self._speed - 5.0)

        self._rpm   = 800.0 + self._speed * 28.0
        self._tps   = max(0.0, self._speed * 0.25)
        self._steer = 25.0 * math.sin(self._t * 0.4)

    # ── 각 메시지 패킹 ────────────────────────────────────────

    def _pack_whl_spd11(self) -> bytes:
        """cCAN WHL_SPD11 (0x386): 4×14bit LE, factor=0.03125"""
        raw = max(0, min(0x3FFF, int(self._speed / 0.03125)))
        buf = bytearray(8)
        for i in range(4):
            struct.pack_into("<H", buf, i * 2, raw)
        return bytes(buf)

    def _pack_whl_spd_i30(self) -> bytes:
        """i30 WHL_SPD (0x4B0): 4×14bit LE, factor=0.03125"""
        return self._pack_whl_spd11()   # 동일 포맷

    def _pack_esp_whl_sf07(self) -> bytes:
        """SF07 ESP_WheelSpeed (0x1F1): 12bit LE @16,28,40,52, factor=0.125"""
        raw = max(0, min(0xFFF, int(self._speed / 0.125)))
        buf = bytearray(8)
        struct.pack_into("<Q", buf, 0,
                         ((raw & 0xFFF) << 16) |
                         ((raw & 0xFFF) << 28) |
                         ((raw & 0xFFF) << 40) |
                         ((raw & 0xFFF) << 52))
        return bytes(buf)

    def _pack_sas11(self) -> bytes:
        """SAS11/SAS1/SAS_Data/S_MDPS11 (0x2B0/0x392):
           SAS_Angle/CR_Mdps_StrAng 0|16 LE S f=0.1"""
        angle_raw = max(-32768, min(32767, int(self._steer / 0.1))) & 0xFFFF
        spd_raw   = max(0, min(255, int(abs(self._steer) * 0.1 / 4)))
        return struct.pack("<HB5x", angle_raw, spd_raw)

    def _pack_ems11(self) -> bytes:
        """EMS11/EMS1/EMS_366 (0x316/0x366): N@16|16 LE f=0.25,
           VS@48|8, TQI@32|8"""
        n_raw  = max(0, min(0xFFFF, int(self._rpm / 0.25)))
        vs_raw = max(0, min(254, int(self._speed)))
        tq_raw = max(0, min(255, int(self._tps / 0.390625)))
        buf = bytearray(8)
        struct.pack_into("<H", buf, 2, n_raw)
        buf[4] = tq_raw   # TQI / TQI_1
        buf[5] = tq_raw   # TQFR / TQI_2
        buf[6] = vs_raw   # VS
        return bytes(buf)

    def _pack_ems12(self) -> bytes:
        """EMS12/EMS2 (0x329): TEMP_ENG@8|8 f=0.75 o=-48, TPS@40|8"""
        temp_raw = max(0, min(255, int((90.0 + 48.0) / 0.75)))   # 90℃
        tps_raw  = max(0, min(255, int((self._tps + 15.0235) / 0.4694836)))
        buf = bytearray(8)
        buf[1] = temp_raw
        buf[5] = tps_raw
        return bytes(buf)

    def _pack_esp12(self) -> bytes:
        """ESP12/ESP2 (0x220): LAT@0|11, LONG@13|11, YAW@40|13"""
        lat_raw = max(0, min(0x7FF, int((0.0  + 10.23) / 0.01)))
        lon_raw = max(0, min(0x7FF, int((0.0  + 10.23) / 0.01)))
        yaw_raw = max(0, min(0x1FFF, int((0.0 + 40.95) / 0.01)))
        buf = bytearray(8)
        val = (lat_raw & 0x7FF) | ((lon_raw & 0x7FF) << 13)
        struct.pack_into("<I", buf, 0, val)
        struct.pack_into("<H", buf, 5, yaw_raw & 0x1FFF)
        return bytes(buf)

    def _pack_tcu1(self) -> bytes:
        """TCU1 (0x43F / i30): CUR_GR@8|4 (3=D), VS_TCU@16|8"""
        buf = bytearray(8)
        buf[1] = self._gear & 0xF
        buf[2] = max(0, min(254, int(self._speed)))
        return bytes(buf)

    def _pack_lvr11(self) -> bytes:
        """LVR11 (0x368, generic): CF_Lvr_GearInf@0|4, CF_Lvr_PosInf@8|4"""
        buf = bytearray(8)
        buf[0] = self._gear & 0xF          # CF_Lvr_GearInf: 3=D
        buf[1] = (self._gear & 0xF)        # CF_Lvr_PosInf: 3=D
        return bytes(buf)

    def _pack_elect_gear(self) -> bytes:
        """ELECT_GEAR (0x372, generic): Elect_Gear_Shifter@0|4"""
        buf = bytearray(8)
        buf[0] = self._gear & 0xF          # 3=D
        return bytes(buf)

    def _pack_clu11(self) -> bytes:
        """CLU11/CLU1 (0x4F1 cCAN / 0x4F0 i30)
           CF_Clu_Vanz @8|9 LE f=0.5, CF_Clu_Odometer @40|24 f=0.1"""
        vanz_raw = max(0, min(0x1FF, int(self._speed / 0.5)))
        odo_raw  = min(0xFFFFFF, int(12500.0 / 0.1))
        buf = bytearray(8)
        struct.pack_into("<H", buf, 1, vanz_raw)
        buf[5] = (odo_raw >> 16) & 0xFF
        buf[6] = (odo_raw >>  8) & 0xFF
        buf[7] =  odo_raw        & 0xFF
        return bytes(buf)

    def _pack_cgw1(self) -> bytes:
        """CGW1 (0x541 cCAN): IGN@0|3 (2=ON), DrvBelt@10|2 (1=착용)"""
        buf = bytearray(8)
        buf[0] = 2          # IGN=ON
        buf[1] = (1 << 2)   # DrvSeatBeltSw bit10 = byte1 bit2
        return bytes(buf)

    def _pack_fatc11(self) -> bytes:
        """FATC11 (0x383 cCAN) / FATC (0x350 i30):
           CR_Fatc_OutTemp@24|8 f=0.5 o=-40 → 20℃=raw120"""
        buf = bytearray(8)
        buf[3] = max(0, min(255, int((20.0 + 40.0) / 0.5)))
        return bytes(buf)

    def _pack_ecu_data2_sf07(self) -> bytes:
        """SF07 ECU_Data2 (0x280): RPM@32|8 f=32"""
        buf = bytearray(8)
        buf[4] = max(0, min(255, int(self._rpm / 32.0)))
        return bytes(buf)

    def _pack_esp_flags_sf07(self) -> bytes:
        """SF07 ESP_Flags (0x153): VehicleSpeed@16|8 f=1"""
        buf = bytearray(8)
        buf[2] = max(0, min(254, int(self._speed)))
        return bytes(buf)

    def _pack_scc11(self) -> bytes:
        """SCC11 / SCC14 (0x420/0x389, generic/ccan):
           MainMode_ACC@0|4, VSetDis@8|8, ACC_ObjDist@24|11 f=0.1"""
        buf = bytearray(8)
        buf[0] = 2           # MainMode_ACC=2 (FOLLOW)
        buf[1] = 80          # VSetDis = 80 km/h
        # ACC_ObjDist@24|11 LE: 30m → raw=300 → buf[3]=0x2C buf[4]=0x01
        obj_raw = 300
        struct.pack_into("<H", buf, 3, obj_raw & 0x7FF)
        return bytes(buf)

    def _pack_scc12(self) -> bytes:
        """SCC12 (0x421, ccan/generic): aReqRaw@0|11 f=0.01 o=-10.23"""
        buf = bytearray(8)
        # 약 -0.5 m/s² 감속 요구
        req_raw = max(0, min(0x7FF, int((-0.5 + 10.23) / 0.01)))
        struct.pack_into("<H", buf, 0, req_raw & 0x7FF)
        return bytes(buf)

    def _pack_lkas11(self) -> bytes:
        """LKAS11 (0x340, ccan/generic):
           CF_Lkas_ActToi@0|1, CR_Lkas_StrToqReq@0|11 f=1 o=-1024"""
        buf = bytearray(8)
        buf[0] = 0x01        # CF_Lkas_ActToi=1
        # CR_Lkas_StrToqReq 0 Nm → raw=1024
        struct.pack_into("<H", buf, 0, (1024 & 0x7FF) | 0x800)
        return bytes(buf)

    def _pack_fca11(self) -> bytes:
        """FCA11 (0x38D, generic) / SCC12 overlap:
           CF_VSM_Warn@4|2 = 0 (경고없음)"""
        return bytes(8)      # all zero

    def _pack_ev_pc(self) -> bytes:
        """EV_PC2 (0x596, generic): CR_Ldc_ActVol_LS_V@0|16 f=0.1"""
        buf = bytearray(8)
        struct.pack_into("<H", buf, 0, int(12.5 / 0.1))  # 12.5V
        return bytes(buf)

    def get_can_frames(self) -> list:
        """모든 시뮬 프레임 반환 [(addr, bytes, bus), ...]"""
        return [
            # ── cCAN / i30 공통 ──────────────────────────────
            (0x386, self._pack_whl_spd11(),     0),  # WHL_SPD11 (cCAN)
            (0x4B0, self._pack_whl_spd_i30(),   0),  # WHL_SPD   (i30)
            (0x2B0, self._pack_sas11(),         0),  # SAS11 / SAS1 / SAS_Data
            (0x392, self._pack_sas11(),         0),  # S_MDPS11 (generic)
            (0x316, self._pack_ems11(),         0),  # EMS11 / EMS1
            (0x366, self._pack_ems11(),         0),  # EMS_366 (generic)
            (0x329, self._pack_ems12(),         0),  # EMS12 / EMS2
            (0x220, self._pack_esp12(),         0),  # ESP12 / ESP2
            (0x43F, self._pack_tcu1(),          0),  # TCU1 / TCU_Data
            (0x368, self._pack_lvr11(),         0),  # LVR11 (generic)
            (0x372, self._pack_elect_gear(),    0),  # ELECT_GEAR (generic)
            (0x4F1, self._pack_clu11(),         0),  # CLU11 (cCAN)
            (0x4F0, self._pack_clu11(),         0),  # CLU1  (i30)
            (0x541, self._pack_cgw1(),          0),  # CGW1  (cCAN)
            (0x383, self._pack_fatc11(),        0),  # FATC11 (cCAN)
            (0x350, self._pack_fatc11(),        0),  # FATC   (i30)
            # ── ADAS ─────────────────────────────────────────
            (0x420, self._pack_scc11(),         0),  # SCC11 (cCAN/generic)
            (0x421, self._pack_scc12(),         0),  # SCC12 (cCAN/generic)
            (0x340, self._pack_lkas11(),        0),  # LKAS11 (cCAN/generic)
            (0x38D, self._pack_fca11(),         0),  # FCA11 (generic)
            # ── EV ───────────────────────────────────────────
            (0x596, self._pack_ev_pc(),         0),  # EV_PC2 LDC 전압
            # ── Santa Fe 2007 ─────────────────────────────────
            (0x1F1, self._pack_esp_whl_sf07(),  0),  # ESP_WheelSpeed
            (0x280, self._pack_ecu_data2_sf07(),0),  # ECU_Data2
            (0x153, self._pack_esp_flags_sf07(),0),  # ESP_Flags / TCS11
        ]

    def print_sim(self):
        print(f"  [시뮬] t={self._t:5.1f}s | "
              f"속도={self._speed:5.1f}km/h | "
              f"RPM={self._rpm:5.0f} | "
              f"조향={self._steer:6.1f}° | "
              f"TPS={self._tps:4.1f}%")


# ──────────────────────────────────────────────────────────────
# 6. 실제 하드웨어 연결 헬퍼
# ──────────────────────────────────────────────────────────────
def read_from_socketcan(dbc_paths: Union[str, list[str]],
                        channel: str = "can0",
                        duration: float = 10.0):
    """python-can SocketCAN 수신"""
    try:
        import can
    except ImportError:
        print("[오류] python-can 미설치: pip install python-can")
        return
    reader = HyundaiCANReader(dbc_paths)
    print(f"[CAN] {channel} 연결 (최대 {duration}s)")
    with can.interface.Bus(channel=channel, bustype="socketcan",
                           bitrate=500000) as bus:
        start, buf = time.time(), []
        for msg in bus:
            buf.append((msg.arbitration_id, bytes(msg.data), 0))
            if len(buf) >= 20:
                reader.update(buf); buf.clear(); reader.print_status()
            if time.time() - start > duration:
                break


def read_from_panda(dbc_paths: Union[str, list[str]],
                    duration: float = 10.0):
    """comma.ai Panda 수신"""
    try:
        from panda import Panda
    except ImportError:
        print("[오류] pandacan 미설치: pip install pandacan")
        return
    reader = HyundaiCANReader(dbc_paths)
    panda  = Panda()
    panda.set_safety_mode(Panda.SAFETY_NOOUTPUT)
    start  = time.time()
    while time.time() - start < duration:
        msgs = panda.can_recv()
        if msgs:
            reader.update([(a, d, b) for a, d, b in msgs])
            reader.print_status()
        time.sleep(0.02)


# ──────────────────────────────────────────────────────────────
# 7. 메인 — 각 DBC 파일로 독립 테스트
# ──────────────────────────────────────────────────────────────
_DBC_CANDIDATES = [
    "hyundai_kia_generic.dbc",   # 가장 넓은 커버리지 → 우선
    "hyundai_2015_ccan.dbc",
    "hyundai_2015_mcan.dbc",
    "hyundai_i30_2014.dbc",
    "hyundai_santafe_2007.dbc",
]

def main():
    # 스크립트 위치에서 DBC 탐색
    available = []
    for p in _DBC_CANDIDATES:
        for base in (_SCRIPT_DIR, "."):
            full = os.path.join(base, p)
            if os.path.isfile(full):
                available.append(full)
                break

    if not available:
        print("[안내] DBC 파일을 스크립트와 같은 폴더에 두세요.")
        print("       또는: reader = HyundaiCANReader('/path/to/file.dbc')")
        print(f"\n등록된 별칭 {len(SIGNAL_ALIASES)}개:")
        for alias, cands in sorted(SIGNAL_ALIASES.items()):
            print(f"  {alias:25s} ← {cands}")
        return

    print("\n" + "=" * 64)
    print("  Hyundai/Kia 범용 CAN 리더 — DBC 독립형 v2")
    print("=" * 64)

    sim = UniversalSimulator()
    steps, dt = 20, 0.5

    for dbc_path in available:
        dbc_name = os.path.basename(dbc_path)
        print(f"\n{'─'*64}")
        print(f"  DBC: {dbc_name}")
        print(f"{'─'*64}")

        try:
            reader = HyundaiCANReader(dbc_path, verbose=True)
        except FileNotFoundError as e:
            print(f"  [건너뜀] {e}")
            continue

        # DBC 구조 요약
        reader.dump_dbc_info()

        # 유효 별칭 목록
        avail = reader.list_available_signals()
        print(f"  매핑된 별칭 ({len(avail)}개): {avail}\n")

        # 시뮬레이션 실행
        sim2 = UniversalSimulator()   # 각 DBC마다 독립 시뮬
        for _ in range(steps):
            sim2.tick(dt)
            sim2.print_sim()
            reader.update(sim2.get_can_frames())
        print()
        reader.print_status()

    print("\n" + "=" * 64)
    if not OPENDBC_AVAILABLE:
        print("  [안내] pip install opendbc 로 opendbc CANParser 사용 가능")
    print("=" * 64)


if __name__ == "__main__":
    main()

    # ── 실제 장치 연결 ────────────────────────────────────────
    # read_from_socketcan("hyundai_kia_generic.dbc", channel="can0")
    # read_from_panda(["hyundai_kia_generic.dbc", "hyundai_2015_mcan.dbc"])

    # ── 디렉터리 자동 스캔 ────────────────────────────────────
    # reader = HyundaiCANReader.from_dir("./dbc")
    # reader.dump_dbc_info()
