#!/usr/bin/env python3
"""VinFast trip log: battery + tire summary after every drive, sent to Telegram.

Runs on the comma as a small loop started from /data/continue.sh (outside the
openpilot tree, so openpilot updates do not remove it). It only reads logs that
openpilot already wrote; it never sends anything on the car's CAN bus.

  trip_logger.py loop           wait for drives to finish, summarize, send
  trip_logger.py route <name>   print the summary for one route (no send)
  trip_logger.py setup          find the Telegram chat id after you message the bot
  trip_logger.py test           send a test message

Telegram settings: /data/vf_trip_logger/telegram.env with TELEGRAM_TOKEN=... and
TELEGRAM_CHAT_ID=... (setup writes the chat id). History: trips.csv next to it.
"""
import bisect
import csv
import glob
import json
import os
import pickle
import statistics
import sys
import time
import urllib.parse
import urllib.request

HOME = "/data/vf_trip_logger"
REALDATA = "/data/media/0/realdata"
ENV_FILE = f"{HOME}/telegram.env"
STATE_FILE = f"{HOME}/state.json"
CSV_FILE = f"{HOME}/trips.csv"
OUTBOX = f"{HOME}/outbox"
CACHE = f"{HOME}/cache"       # per-segment parse results, removed once the route is summarized
CACHE_VERSION = 3
WORKERS = 4                    # segments read in parallel (8 cores, keep some free)

INFO_DBC = "vinfast_vf8_info_can"
INFO_BUS = 4          # USB red panda on the MHU connector
EDGE_S = 20.0         # ignore the first/last seconds: ECUs send default values while waking/sleeping
ROUTE_IDLE_S = 60     # a route is finished when no segment changed for this long
LOOP_S = 20           # comma can power off a few minutes after the car does, so check often

# Values ECUs send while a signal is not valid yet
INVALID = {
  "BMS_SOE": (0,), "CCU_InteriorTemp": (0, 87.5), "MHU_STAT_AmbientTemp": (-40.0,),
  "BMS_SOH": (0, 100.0), "BMS_Display_SOC": (50.0,), "BMS_SocActual_EST": (50.0,),
  "BMS_MinCellTemp": (0, 215.0), "BMS_MaxCellTemp": (0, 215.0),
  "BMS_HVPackVol_MEAS": (0,), "SOH_SUL": (255.0,), "LV_SOC": (255.0,),
  "BMS_MinCellVol": (0,), "BMS_MaxCellVol": (0,), "VCU_RunningRange": (0,),
}

WANT = {
  "BMS_Sts": ["BMS_SOH", "BMS_SOE"],  # SOE: energy left in the pack, kWh
  "IC_SENSOR": ["MHU_STAT_AmbientTemp"],
  "CCU_TEMP_PRESSURE": ["CCU_InteriorTemp"],
  "CCU_STATUS": ["CCU_STAT_OnOff"],
  "BCM_Comfort_Confirm_sts": ["BCM_STAT_ClimateKeepOnSts"],  # camp mode (keep climate on): 0 = off
  "BMS_Sts_0x214": ["BMS_Display_SOC"],
  "BMS_HVMeas1": ["BMS_HVPackVol_MEAS"],
  "BMS_CurMeas": ["BMS_PackCur_MEAS"],
  "BMS_VolMeas1": ["BMS_MinCellVol", "BMS_MaxCellVol"],
  "BMS_CellTemp": ["BMS_MinCellTemp", "BMS_MaxCellTemp"],
  "VCU_HVsystem_status": ["VCU_RunningRange"],
  "BCM_ODO": ["Odometer_BCM"],
  "BCM_VOLTAGE": ["UBatt", "LV_SOC"],
  "BAS_Measured_Data": ["SOH_SUL"],
  "TPMS_TirePressure": None,  # all signals: names are checked on the car
  # charging: gun plugged in, live power, charger limit, time left, target
  "VCU_ChargingConnection": ["VCU_AcChgGunIn", "VCU_DCChgGunIn"],
  "VCU_DCCharging_Info": ["CurrentDCChargingPower", "DCCharging_MaxChargingPower"],
  "VCU_ACCharging_Info": ["CurrentACChargingPower"],
  "BMS_ChgParamReq": ["BMS_RemainChargeTime"],
  "MHU_EvSetting": ["MHU_ChargeSetTargetSOC"],
  "IDB_STATUS": ["MCPressure"],  # brake master cylinder pressure: > FRICTION_BAR means friction brakes, else regen only
}

# Alerts. 🔴 = act now, 🟠 = check soon, 📉 = information
SOH_STEP = 0.5            # % : smallest main-battery SOH change the BMS reports
CELL_DELTA_WARN_MV = 30   # cell voltage spread
CELL_DELTA_CRIT_MV = 60
LV_SOH_WARN = 75.0        # 12V battery health (battery sensor): plan a replacement
LV_SOH_CRIT = 65.0        # replace now: a weak 12V battery can leave the car unable to start
LV_V_LOW = 12.8           # 12V while driving: the DC-DC normally holds ~13.5 V
LV_SOC_WARN = 70.0        # 12V charge level
TIRE_LOW_WARN_BAR = 2.2
TIRE_LOW_CRIT_BAR = 1.9
TIRE_HIGH_WARN_BAR = 3.2
TIRE_DROP_WARN = 0.15     # below this tire's usual pressure (median of the last 10 trips)
TIRE_AXLE_DIFF = 0.25     # left vs right on the same axle
TIRE_TRIP_DROP = 0.10     # lost during the drive (pressure normally rises as tires warm up)
TIRE_VN = {"FL": "trước trái", "FR": "trước phải", "RL": "sau trái", "RR": "sau phải"}
MIN_KM = 0.5            # shorter sessions are logged but not sent
SEND_LOCATION = True    # Google Maps links (parking spot, charger) in the messages
CAPACITY_MIN_SOC = 30.0 # % : a charge this big gives a usable-capacity reading
PARK_MIN_H = 3.0        # parked at least this long: report the drain
PARK_DRAIN_WARN = 2.0   # %/day while parked (no charging): something kept the car awake
# Car left awake after ignition off (camp mode forgotten). Offroad the pandas stop CAN
# (power save), but still report the car's 12V: ~14 V while the DC-DC runs (car awake),
# ~12.0-12.6 V once it sleeps.
AWAKE_V = 13.0            # above: car awake
ASLEEP_V = 12.8           # below: car asleep
CAMP_REMIND_MIN = 20      # camp mode on at ignition off: first reminder (after the charge, if charging)
AWAKE_REMIND_MIN = 45     # awake without camp mode (climate left on, a door open...)
REMIND_EVERY_MIN = 60
MAX_REMINDERS = 2         # per parking: then stop, even if the car stays awake (camping on purpose)
VN_UTC_OFFSET_H = 7
# Braking: a deceleration sample is aEgo < DECEL_MIN while moving faster than DECEL_SPEED, brake pedal not pressed.
# Friction brakes are in use when MCPressure > FRICTION_BAR (routes 55-77: one-pedal regen stays at -0.5, friction 2-50).
DECEL_MIN = -0.3        # m/s^2
DECEL_SPEED = 3.0       # m/s
FRICTION_BAR = 2.0
CHG_GAP_S = 30.0        # gun-in samples closer than this are one charging session


def vn_time(t):
  """The comma's clock is UTC; Vietnam is UTC+7 all year."""
  return time.gmtime(t + VN_UTC_OFFSET_H * 3600)


def log(msg):
  print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


# ---------- CAN decoding ----------

def build_decoders():
  from opendbc.can.dbc import DBC
  dbc = DBC(INFO_DBC)
  dec = {}
  for m in dbc.msgs.values():
    if m.name not in WANT:
      continue
    names = WANT[m.name]
    sigs = [s for s in m.sigs.values() if (names is None and not s.name.upper().startswith(("CHK", "CRC", "ALIV", "ALV", "CHSKM")))
            or (names is not None and s.name in names)]
    dec[m.address] = (m.name, sigs)
  return dec


def decode_sig(s, dat: bytes) -> float:
  if s.is_little_endian:
    x = (int.from_bytes(dat, "little") >> s.start_bit) & ((1 << s.size) - 1)
  else:
    x, b = 0, s.msb
    for _ in range(s.size):
      x = (x << 1) | ((dat[b // 8] >> (b % 8)) & 1)
      b = b - 1 if b % 8 else b + 15
  if s.is_signed and x >= 1 << (s.size - 1):
    x -= 1 << s.size
  return x * s.factor + s.offset


def segments(route):
  segs = glob.glob(f"{REALDATA}/{route}--*")
  return sorted(segs, key=lambda p: int(p.rsplit("--", 1)[1]))


_DEC = None


def read_segment(seg):
  """(series, speed) of one segment. Cached on disk, so a summary cut by power-off resumes."""
  global _DEC
  files = glob.glob(f"{seg}/rlog*") or glob.glob(f"{seg}/qlog*")
  if not files:
    return {}, []
  st = os.stat(files[0])
  cache = f"{CACHE}/{os.path.basename(seg)}.pkl"
  key = (files[0], st.st_size, st.st_mtime, CACHE_VERSION)
  try:
    with open(cache, "rb") as f:
      k, data = pickle.load(f)
    if k == key:
      return data
  except (OSError, EOFError, pickle.PickleError, ValueError):
    pass

  from openpilot.tools.lib.logreader import LogReader
  if _DEC is None:
    _DEC = build_decoders()
  dec = {a: sigs for a, (_, sigs) in _DEC.items()}
  series, speed = {}, []
  try:
    # hot loop: read each capnp field once, and only for the events kept
    for ev in LogReader(files[0]):
      w = ev.which()
      if w == "can":
        t = ev.logMonoTime * 1e-9
        for c in ev.can:
          if c.src != INFO_BUS:
            continue
          sigs = dec.get(c.address)
          if sigs:
            dat = bytes(c.dat)
            for sg in sigs:
              series.setdefault(sg.name, []).append((t, decode_sig(sg, dat)))
      elif w == "carState":
        t = ev.logMonoTime * 1e-9
        cs = ev.carState
        speed.append((t, cs.vEgo))
        acc = series.setdefault("_aEgo", [])  # 100 Hz: keep 10 Hz
        if not acc or t - acc[-1][0] >= 0.1:
          acc.append((t, cs.aEgo))
          series.setdefault("_brake", []).append((t, 1.0 if cs.brakePressed else 0.0))
      elif w == "carControl":  # openpilot controlling gas/brake: keep the changes only
        la = 1.0 if ev.carControl.longActive else 0.0
        lng = series.setdefault("_long", [])
        if not lng or lng[-1][1] != la:
          lng.append((ev.logMonoTime * 1e-9, la))
      elif w == "selfdriveState":  # 100 Hz: keep the changes only
        en = 1.0 if ev.selfdriveState.enabled else 0.0
        eng = series.setdefault("_engaged", [])
        if not eng or eng[-1][1] != en:
          eng.append((ev.logMonoTime * 1e-9, en))
      elif w == "gpsLocationExternal":  # ~10 Hz: keep 1 fix per second
        g = ev.gpsLocationExternal
        t = ev.logMonoTime * 1e-9
        lat = series.setdefault("_lat", [])
        if g.hasFix and g.horizontalAccuracy < 50 and (not lat or t - lat[-1][0] >= 1.0):
          lat.append((t, g.latitude))
          series.setdefault("_lon", []).append((t, g.longitude))
  except Exception as e:  # a segment cut by power-off can be truncated
    log(f"{seg}: {e}")
  try:
    os.makedirs(CACHE, exist_ok=True)
    with open(cache + ".tmp", "wb") as f:
      pickle.dump((key, (series, speed)), f, protocol=pickle.HIGHEST_PROTOCOL)
    os.replace(cache + ".tmp", cache)
  except OSError:
    pass
  return series, speed


def read_route(route):
  """Segments are read in parallel (the comma is idle once the car is off); results are merged in order."""
  segs = segments(route)
  if WORKERS > 1 and len(segs) > 1:
    import multiprocessing
    with multiprocessing.get_context("fork").Pool(min(WORKERS, len(segs))) as pool:
      parts = pool.map(read_segment, segs, chunksize=1)
  else:
    parts = [read_segment(seg) for seg in segs]
  series, speed = {}, []
  for ser, spd in parts:
    for k, v in ser.items():
      series.setdefault(k, []).extend(v)
    speed.extend(spd)
  return series, speed


def drop_cache(route):
  for seg in segments(route):
    try:
      os.remove(f"{CACHE}/{os.path.basename(seg)}.pkl")
    except OSError:
      pass


# ---------- summary ----------

def clean(points, name):
  if not points:
    return []
  t_start, t_end = points[0][0] + EDGE_S, points[-1][0] - EDGE_S
  bad = INVALID.get(name, ())
  inner = [(t, v) for t, v in points if t_start <= t <= t_end and v not in bad]
  return inner or [(t, v) for t, v in points if v not in bad]


def vals(series, name):
  return [v for _, v in clean(series.get(name, []), name)]


def med(xs):
  return statistics.median(xs) if xs else None


def start_end(series, name, n=30):
  xs = vals(series, name)
  if not xs:
    return None, None
  return med(xs[:n]), med(xs[-n:])


def charge_periods(series):
  """[(t_start, t_end, kind)] while a charging gun is plugged in."""
  pts = sorted([(t, "DC") for t, v in series.get("VCU_DCChgGunIn", []) if v == 1] +
               [(t, "AC") for t, v in series.get("VCU_AcChgGunIn", []) if v == 1])
  out = []
  for t, kind in pts:
    if out and t - out[-1][1] <= CHG_GAP_S:
      out[-1][1] = t
    else:
      out.append([t, t, kind])
  return [tuple(p) for p in out if p[1] - p[0] >= 5.0]


def value_near(series, name, t, before=True, window=60.0):
  """Median valid value in the window just before (or after) t."""
  bad = INVALID.get(name, ())
  pts = series.get(name, [])
  xs = [v for tt, v in pts if v not in bad and (t - window <= tt <= t if before else t <= tt <= t + window)]
  return med(xs)


def energy_kwh(series, keep):
  """Pack energy in kWh, + = into the pack (charging/regen), - = out (driving), over samples where keep(t)."""
  v = clean(series.get("BMS_HVPackVol_MEAS", []), "BMS_HVPackVol_MEAS")
  i = series.get("BMS_PackCur_MEAS", [])
  if not v or not i:
    return None
  vi, e = 0, 0.0
  for (ta, ia), (tb, _) in zip(i, i[1:]):
    if tb - ta > 5.0 or not keep(ta):
      continue
    while vi + 1 < len(v) and v[vi + 1][0] <= ta:
      vi += 1
    e += v[vi][1] * ia * (tb - ta)
  return e / 3.6e6


def braking(series):
  """Seconds of deceleration with openpilot controlling gas/brake and with the driver (no brake pedal), and the share
  of it on friction brakes (MCPressure). The car blends regen and friction itself; quick decel build-ups use friction."""
  acc = series.get("_aEgo", [])
  mc = sorted(series.get("MCPressure", []))
  if not acc or not mc:
    return {}
  lng = sorted(series.get("_long", []))
  brk = dict(series.get("_brake", []))
  spd = {}
  mc_t = [t for t, _ in mc]
  out = {"op": [0, 0], "drv": [0, 0]}
  j, state = 0, 0.0
  for t, a in sorted(acc):
    while j < len(lng) and lng[j][0] <= t:
      state = lng[j][1]
      j += 1
    if a >= DECEL_MIN or brk.get(t, 0.0):
      continue
    k = bisect.bisect_left(mc_t, t)
    if k >= len(mc) or abs(mc[k][0] - t) > 0.5:
      continue
    key = "op" if state else "drv"
    out[key][0] += 1
    out[key][1] += mc[k][1] > FRICTION_BAR
  r = {}
  for key, (n, fric) in out.items():
    if n:
      r[f"decel_{key}_s"] = n / 10.0
      r[f"decel_{key}_fric"] = fric / n
  return r


def summarize(route, series, speed):
  r = {"route": route}
  r["start"] = None
  seg0 = segments(route)
  t_wall = (os.path.getmtime(seg0[0]) - 60) if seg0 else None
  t_mono0 = speed[0][0] if speed else min((p[0][0] for p in series.values() if p), default=None)
  if t_wall:
    r["start"] = time.strftime("%Y-%m-%d %H:%M", vn_time(t_wall))
    r["start_ts"] = round(t_wall)
    r["end_ts"] = round(max(os.path.getmtime(p) for p in seg0))

  periods = charge_periods(series)
  driving = lambda t: not any(a - 5.0 <= t <= b + 5.0 for a, b, _ in periods)  # noqa: E731
  drive = [p for p in speed if driving(p[0])]
  if speed:
    dist = sum(0.5 * (a[1] + b[1]) * (b[0] - a[0]) for a, b in zip(drive, drive[1:]) if b[0] - a[0] < 5.0)
    r["km"] = dist / 1000.0
    r["minutes"] = sum(b[0] - a[0] for a, b in zip(drive, drive[1:]) if b[0] - a[0] < 5.0) / 60.0
    moving = [v for _, v in drive if v > 1.0]
    r["avg_kmh"] = statistics.mean(moving) * 3.6 if moving else 0.0

  route_end = max((p[-1][0] for p in series.values() if p), default=0)
  charges = []
  for a, b, kind in periods:
    inside = lambda t, a=a, b=b: a <= t <= b  # noqa: E731
    pw_name = "CurrentDCChargingPower" if kind == "DC" else "CurrentACChargingPower"
    pw = [x for t, x in series.get(pw_name, []) if inside(t) and 0 < x < 1000]
    cap = [x for t, x in series.get("DCCharging_MaxChargingPower", []) if inside(t) and 0 < x < 1000]
    c = {
      "kind": kind,
      "start": time.strftime("%H:%M", vn_time(t_wall + a - t_mono0)) if t_wall and t_mono0 else None,
      "minutes": (b - a) / 60.0,
      "soc_start": value_near(series, "BMS_Display_SOC", a, before=True),
      "soc_end": value_near(series, "BMS_Display_SOC", b, before=True, window=30.0),
      "kwh": energy_kwh(series, inside),
      "max_kw": max(pw) if pw else None,
      "charger_kw": max(cap) if kind == "DC" and cap else None,
      "target": value_near(series, "MHU_ChargeSetTargetSOC", b, window=600.0),
      "remain_min": value_near(series, "BMS_RemainChargeTime", b, window=30.0),
      "ongoing": route_end - b < CHG_GAP_S,  # still plugged in when the comma stopped recording
      "soe_start": value_near(series, "BMS_SOE", a, before=True),
      "soe_end": value_near(series, "BMS_SOE", b, before=True, window=30.0),
      "lat": value_near(series, "_lat", a, before=False, window=120.0) or value_near(series, "_lat", a, window=300.0),
      "lon": value_near(series, "_lon", a, before=False, window=120.0) or value_near(series, "_lon", a, window=300.0),
    }
    if c["soe_start"] is not None and c["soe_end"] is not None and c["soe_end"] >= c["soe_start"]:
      c["kwh_bms"] = c["soe_end"] - c["soe_start"]  # energy the BMS counts into the pack
    if c["kwh"] is not None and c["soc_start"] is not None and c["soc_end"] is not None and c["soc_end"] - c["soc_start"] >= 1.0:
      c["kwh_per_pct"] = c["kwh"] / (c["soc_end"] - c["soc_start"])
    charges.append(c)
  r["charges"] = charges
  # camp mode in the last 30 s before the comma stopped recording (raw: the edge trim would cut it)
  camp = [v for t, v in series.get("BCM_STAT_ClimateKeepOnSts", []) if t >= route_end - 30.0]
  r["camp_end"] = bool(camp) and camp[-1] != 0
  if charges and charges[-1]["ongoing"]:  # the drive ended at the charger: range before plugging in
    r["soc_drive_end"] = charges[-1]["soc_start"]
    r["range_drive_end"] = value_near(series, "VCU_RunningRange", periods[-1][0])

  r["soc_start"], r["soc_end"] = start_end(series, "BMS_Display_SOC")
  r["soe_start"], r["soe_end"] = start_end(series, "BMS_SOE")
  lat, lon = series.get("_lat", []), series.get("_lon", [])
  if lat and lon:  # where the car was left
    r["lat"], r["lon"] = round(lat[-1][1], 5), round(lon[-1][1], 5)

  # openpilot: distance driven while engaged, and how often it was disengaged
  eng = sorted(series.get("_engaged", []))
  if eng and drive:
    j, state, op = 0, 0.0, 0.0
    for a, b in zip(drive, drive[1:]):
      while j < len(eng) and eng[j][0] <= a[0]:
        state = eng[j][1]
        j += 1
      if state and b[0] - a[0] < 5.0:
        op += 0.5 * (a[1] + b[1]) * (b[0] - a[0])
    r["op_km"] = op / 1000.0
    r["disengage"] = sum(1 for x, y in zip(eng, eng[1:]) if x[1] == 1.0 and y[1] == 0.0)

  try:  # new in v3: never lose the trip message over it
    r.update(braking(series))
  except Exception as e:  # noqa: BLE001
    log(f"braking stats: {e}")

  # climate: outside / cabin temperature and how long the climate system was on, while driving
  amb = [v for t, v in clean(series.get("MHU_STAT_AmbientTemp", []), "MHU_STAT_AmbientTemp") if driving(t) and -30 < v < 60]
  cab = [v for t, v in clean(series.get("CCU_InteriorTemp", []), "CCU_InteriorTemp") if driving(t) and 0 < v < 70]
  onoff = [v for t, v in clean(series.get("CCU_STAT_OnOff", []), "CCU_STAT_OnOff") if driving(t)]
  if amb:
    r["amb_min"], r["amb_max"], r["amb_avg"] = min(amb), max(amb), statistics.mean(amb)
  if cab:
    r["cabin_min"], r["cabin_max"] = min(cab), max(cab)
  if onoff:
    r["ac_share"] = sum(1 for v in onoff if v) / len(onoff)
  r["range_start"], r["range_end"] = start_end(series, "VCU_RunningRange")
  r["soh"] = med(vals(series, "BMS_SOH"))
  odo = vals(series, "Odometer_BCM")
  r["odo"] = max(odo) if odo else None

  # Driving energy (pack current is + into the pack), charging left out
  e = energy_kwh(series, driving)
  if e is not None:
    r["kwh"] = max(0.0, -e)
    if r.get("km", 0) > 1:
      r["kwh_100km"] = r["kwh"] / r["km"] * 100

  mn, mx = vals(series, "BMS_MinCellVol"), vals(series, "BMS_MaxCellVol")
  if mn and mx:
    r["cell_min"], r["cell_max"] = min(mn), max(mx)
    r["cell_delta_mv"] = max(b - a for a, b in zip(mn, mx)) * 1000
  tmin, tmax = vals(series, "BMS_MinCellTemp"), vals(series, "BMS_MaxCellTemp")
  if tmin and tmax:
    r["pack_temp"] = f"{min(tmin):.0f}-{max(tmax):.0f}"
  r["lv_soh"] = med(vals(series, "SOH_SUL"))
  r["lv_v"] = med(vals(series, "UBatt"))
  r["lv_soc"] = med(vals(series, "LV_SOC"))

  tires, tire_trip = {}, {}
  for name in series:
    if name.endswith("TirePress"):
      pts = [(t, x) for t, x in clean(series[name], name) if 0 < x < 349]  # 0 / 255 raw = no reading
      xs = [x for t, x in pts if driving(t)] or [x for _, x in pts]
      if xs:
        tires[name] = med(xs)
        # start/end of the leg that lost the most pressure
        legs, cur = [], []
        for t, x in pts:
          if driving(t):
            cur.append(x)
          elif cur:
            legs.append(cur)
            cur = []
        legs = [l for l in legs + [cur] if l] or [xs]
        tire_trip[name] = max(((med(l[:30]), med(l[-30:])) for l in legs), key=lambda se: se[0] - se[1])
  r["tires"] = tires
  r["tire_trip"] = tire_trip
  r["tire_sensor_missing"] = bool(series) and not tires
  # the car's own TPMS warnings (non-zero code during the drive)
  r["tire_alarms"] = [short(n) for n in series if n.endswith("TirePressAlarm") and any(vals(series, n))]
  r["tire_temp_alarm"] = any(vals(series, "TPMS_TireTempAlarm"))
  return r


def tire_bar(x):
  # DBC units are not stored; kPa if it looks like kPa
  return x / 100.0 if x > 20 else x


def last_soh(history):
  for h in reversed(history):
    try:
      return float(h["soh"])
    except (KeyError, TypeError, ValueError):
      continue
  return None


def tire_label(name):
  return TIRE_VN.get(short(name), name)


def tire_alerts(r, history):
  out = []
  if r.get("tire_alarms"):
    out.append("🔴 Xe báo lỗi áp suất lốp: " + ", ".join(TIRE_VN.get(k, k) for k in r["tire_alarms"]))
  if r.get("tire_temp_alarm"):
    out.append("🔴 Xe báo lốp quá nóng")
  if r.get("tire_sensor_missing"):
    out.append("🟠 Không đọc được cảm biến áp suất lốp")
  bars = {short(n): tire_bar(p) for n, p in r.get("tires", {}).items()}
  for name, p in r.get("tires", {}).items():
    bar, label = tire_bar(p), tire_label(name)
    usual = [tire_bar(float(h[f"tire:{name}"])) for h in history[-10:] if h.get(f"tire:{name}")]
    start, end = (tire_bar(x) for x in r["tire_trip"].get(name, (p, p)))
    if bar < TIRE_LOW_CRIT_BAR:
      out.append(f"🔴 Lốp {label} rất thấp: {bar:.2f} bar. Kiểm tra/bơm ngay")
    elif bar < TIRE_LOW_WARN_BAR:
      out.append(f"🟠 Lốp {label} thấp: {bar:.2f} bar. Nên bơm thêm")
    elif bar > TIRE_HIGH_WARN_BAR:
      out.append(f"🟠 Lốp {label} quá căng: {bar:.2f} bar")
    elif usual and statistics.median(usual) - bar > TIRE_DROP_WARN:
      out.append(f"🟠 Lốp {label} non hơn mọi khi {statistics.median(usual) - bar:.2f} bar"
                 f" ({statistics.median(usual):.2f} → {bar:.2f}). Có thể xì chậm")
    if start - end > TIRE_TRIP_DROP:
      out.append(f"🔴 Lốp {label} tụt {start - end:.2f} bar ngay trong chuyến ({start:.2f} → {end:.2f}). Có thể đang xì")
  for left, right, axle in (("FL", "FR", "trước"), ("RL", "RR", "sau")):
    if left in bars and right in bars and abs(bars[left] - bars[right]) > TIRE_AXLE_DIFF:
      out.append(f"🟠 Hai lốp {axle} lệch nhau {abs(bars[left] - bars[right]):.2f} bar"
                 f" (trái {bars[left]:.2f}, phải {bars[right]:.2f})")
  return out


def alerts(r, history):
  out = []
  # Main (high-voltage) battery
  prev = last_soh(history)
  if r.get("soh") is not None and prev is not None and prev - r["soh"] >= SOH_STEP - 1e-6:
    out.append(f"📉 Pin chính chai thêm một bậc: sức khỏe {prev:.1f}% → {r['soh']:.1f}%"
               f" (odo {fmt(r.get('odo'), '{:.0f}')} km)")
  d = r.get("cell_delta_mv")
  if d is not None and d > CELL_DELTA_CRIT_MV:
    out.append(f"🔴 Pin chính: các cell lệch {d:.0f} mV, cao bất thường. Nên đưa xe đi kiểm tra")
  elif d is not None and d > CELL_DELTA_WARN_MV:
    out.append(f"🟠 Pin chính: các cell lệch {d:.0f} mV (bình thường dưới {CELL_DELTA_WARN_MV} mV)")
  # 12V battery
  if r.get("lv_soh") is not None and r["lv_soh"] < LV_SOH_CRIT:
    out.append(f"🔴 Ắc quy 12V yếu ({r['lv_soh']:.0f}%): nên thay ngay, để lâu xe có thể không khởi động được")
  elif r.get("lv_soh") is not None and r["lv_soh"] < LV_SOH_WARN:
    out.append(f"🟠 Ắc quy 12V bắt đầu yếu ({r['lv_soh']:.0f}%): nên kiểm tra và tính chuyện thay")
  if r.get("lv_v") is not None and r["lv_v"] < LV_V_LOW:
    out.append(f"🟠 Ắc quy 12V chỉ {r['lv_v']:.2f} V khi đang chạy (bình thường ~13,5 V): hệ thống sạc 12V có thể có vấn đề")
  if r.get("lv_soc") is not None and r["lv_soc"] < LV_SOC_WARN:
    out.append(f"🟠 Ắc quy 12V chỉ còn {r['lv_soc']:.0f}% điện")
  p = r.get("park")
  if p and p["hours"] >= 6 and p["drain_pct"] >= 1.0 and p["per_day"] > PARK_DRAIN_WARN:
    out.append(f"🟠 Pin hao {p['drain_pct']:.1f}% trong {hm(p['hours'] * 60)} đỗ xe (≈ {p['per_day']:.1f}%/ngày, bình thường dưới"
               f" {PARK_DRAIN_WARN:.0f}%). Có thể xe không ngủ: cắm trại, điều hòa, canh gác, hoặc cửa chưa đóng")
  out += tire_alerts(r, history)
  return sorted(out, key=lambda a: {"🔴": 0, "🟠": 1}.get(a[0], 2))  # most urgent first


def short(name):
  for k in ("FL", "FR", "RL", "RR"):
    if k in name.upper():
      return k
  return name


def fmt(x, f="{:.1f}", none="—"):
  return none if x is None else f.format(x)


def pct(x):
  return fmt(x, "{:.0f}")


def kw(x):
  return fmt(x, "{:.0f}")


def maps(lat, lon):
  if not SEND_LOCATION or lat is None or lon is None:
    return None
  return f"https://maps.google.com/?q={lat:.5f},{lon:.5f}"


def capacity_kwh(kwh, soc_added):
  """kWh per 0-100% of the displayed SOC, from a big charge. Kept in trips.csv as a long-term trend only:
  the displayed % has a buffer, so this is not the pack's real capacity."""
  if kwh is None or soc_added is None or soc_added < CAPACITY_MIN_SOC:
    return None
  return round(kwh / soc_added * 100, 1)


def charge_lines(c):
  power = f"công suất cao nhất {kw(c.get('max_kw'))} kW"
  if c.get("charger_kw"):
    power += f" (trụ tối đa {kw(c['charger_kw'])} kW)"
  where = maps(c.get("lat"), c.get("lon"))
  if c["ongoing"]:
    out = [f"⚡ Đang sạc {c['kind']} từ {c.get('start') or '—'}: {pct(c['soc_start'])}% → {pct(c['soc_end'])}% lúc comma tắt",
           f"   {power[0].upper() + power[1:]}"]
    if c.get("remain_min") and c.get("target"):
      out[-1] += f" · xe báo còn ~{c['remain_min']:.0f} phút để đạt {pct(c['target'])}%"
  else:
    added = (c["soc_end"] - c["soc_start"]) if c["soc_end"] is not None and c["soc_start"] is not None else None
    kwh = c.get("kwh_bms", c.get("kwh"))
    out = [f"⚡ Sạc {c['kind']} lúc {c.get('start') or '—'}, {c['minutes']:.0f} phút: {pct(c['soc_start'])}% → {pct(c['soc_end'])}%"
           + (f" (+{added:.0f}%)" if added is not None else ""),
           f"   {fmt(kwh)} kWh vào pin · {power}"]
  if where:
    out.append(f"   Trạm sạc: {where}")
  return out


def prev_charge_lines(c):
  """A charge that went on after the comma stopped recording, finished by the next drive's start SOC."""
  added = c["soc_now"] - c["soc_start"]
  line2 = f"   công suất cao nhất {kw(c.get('max_kw'))} kW"
  if c.get("charger_kw"):
    line2 += f" (trụ tối đa {kw(c['charger_kw'])} kW)"
  if c.get("kwh_bms") is not None:
    line2 = f"   {c['kwh_bms']:.1f} kWh vào pin ·" + line2[2:]
  elif c.get("kwh_per_pct"):
    line2 = f"   ≈ {added * c['kwh_per_pct']:.0f} kWh vào pin ·" + line2[2:]
  out = [f"⚡ Lần sạc trước ({c['kind']}, bắt đầu {c.get('start') or '—'}): {pct(c['soc_start'])}% → {pct(c['soc_now'])}% (+{added:.0f}%)",
         line2]
  where = maps(c.get("lat"), c.get("lon"))
  if where:
    out.append(f"   Trạm sạc: {where}")
  return out


def park_line(r):
  p = r.get("park")
  if not p:
    return None
  if p["drain_pct"] <= 0.05:
    return f"🌙 Đỗ {hm(p['hours'] * 60)} trước chuyến này: pin không hao"
  return (f"🌙 Đỗ {hm(p['hours'] * 60)} trước chuyến này: hao {p['drain_pct']:.1f}%"
          + (f" (≈ {p['per_day']:.1f}%/ngày)" if p["hours"] >= 6 else ""))


def message(r, warn):
  lines = []
  if warn:
    lines += warn + [""]
  head = f"🚗 Chuyến {r.get('start') or r['route']}"
  if "km" in r:
    head += f" · {r['km']:.1f} km · {r['minutes']:.0f} phút · TB {r['avg_kmh']:.0f} km/h"
  if park_line(r):
    lines.append(park_line(r))
  if r.get("prev_charge"):
    lines += prev_charge_lines(r["prev_charge"])
  lines.append(head)
  chain = f"{pct(r['soc_start'])}%"
  for c in r.get("charges", []):
    chain += f" → {pct(c['soc_start'])}%"
    if not c["ongoing"]:
      chain += f", sạc lên {pct(c['soc_end'])}%"
  if not (r.get("charges") and r["charges"][-1]["ongoing"]):
    chain += f" → {pct(r['soc_end'])}%"
  left = f" ({r['soe_end']:.1f} kWh)" if r.get("soe_end") is not None and not (r.get("charges") and r["charges"][-1]["ongoing"]) else ""
  lines.append(f"🔋 Pin chính: {chain}{left}, còn {pct(r.get('range_drive_end', r['range_end']))} km")
  if "kwh" in r:
    lines.append(f"   Tiêu thụ {r['kwh']:.1f} kWh" + (f" ({r['kwh_100km']:.1f} kWh/100 km)" if "kwh_100km" in r else ""))
  lines.append(f"   Sức khỏe pin chính {fmt(r['soh'])}% (mới = 100%) · cell lệch {fmt(r.get('cell_delta_mv'), '{:.0f}')} mV"
               f" · {r.get('pack_temp', '—')} °C")
  for c in r.get("charges", []):
    lines += charge_lines(c)
  if r.get("camp_end"):
    lines.append("⛺ Chế độ cắm trại đang bật lúc tắt máy · comma sẽ nhắc nếu quên tắt")
  if r.get("op_km") is not None and r.get("km", 0) >= MIN_KM:
    lines.append(f"🤖 openpilot lái {r['op_km']:.1f}/{r['km']:.1f} km ({100 * r['op_km'] / r['km']:.0f}%)"
                 f" · {r.get('disengage', 0)} lần ngắt")
  if r.get("decel_op_s", 0) >= 5:
    line = f"🛑 comma giảm tốc {r['decel_op_s']:.0f} s, phanh ma sát {100 * r['decel_op_fric']:.0f}%"
    if r.get("decel_drv_s", 0) >= 5:
      line += f" · tài xế tự giảm tốc {r['decel_drv_s']:.0f} s, ma sát {100 * r['decel_drv_fric']:.0f}%"
    lines.append(line + " (còn lại là phanh tái sinh)")
  if r.get("amb_avg") is not None:
    amb = f"{r['amb_min']:.0f}" if round(r["amb_min"]) == round(r["amb_max"]) else f"{r['amb_min']:.0f}–{r['amb_max']:.0f}"
    line = f"🌡 Ngoài trời {amb} °C"
    if r.get("cabin_min") is not None:
      cab = f"{r['cabin_min']:.0f}" if round(r["cabin_min"]) == round(r["cabin_max"]) else f"{r['cabin_min']:.0f}–{r['cabin_max']:.0f}"
      line += f" · trong xe {cab} °C"
    if r.get("ac_share") is not None:
      line += " · điều hòa " + ("tắt" if r["ac_share"] < 0.05 else "bật" if r["ac_share"] > 0.95 else f"bật {100 * r['ac_share']:.0f}% thời gian")
    lines.append(line)
  lines.append(f"🔌 Ắc quy 12V: {fmt(r['lv_v'], '{:.2f}')} V · sức khỏe ắc quy {fmt(r['lv_soh'], '{:.0f}')}%")
  t = {short(k): tire_bar(v) for k, v in r["tires"].items()}
  if t:
    g = lambda k: f"{t[k]:.2f}" if k in t else "—"  # noqa: E731
    lines.append(f"🛞 Lốp (bar): trước T {g('FL')} · P {g('FR')} | sau T {g('RL')} · P {g('RR')}")
  lines.append(f"📍 Odo {fmt(r['odo'], '{:,.0f}').replace(',', '.')} km")
  where = maps(r.get("lat"), r.get("lon"))
  if where:
    lines.append(f"🅿️ Đỗ xe: {where}")
  return "\n".join(lines)


# ---------- storage ----------

def load_json(path, default):
  try:
    with open(path) as f:
      return json.load(f)
  except (OSError, ValueError):
    return default


def save_json(path, obj):
  tmp = path + ".tmp"
  with open(tmp, "w") as f:
    json.dump(obj, f)
  os.replace(tmp, path)


def history():
  try:
    with open(CSV_FILE, newline="") as f:
      return list(csv.DictReader(f))
  except OSError:
    return []


def append_csv(r):
  row = {k: v for k, v in r.items() if k not in ("tires", "tire_alarms", "tire_trip", "charges", "prev_charge", "park")}
  if r.get("park"):
    row.update({f"park_{k}": v for k, v in r["park"].items()})
  if r.get("charges"):  # the last charge, flat; an ongoing one is finished by the next route
    row.update({f"chg_{k}": v for k, v in r["charges"][-1].items()})
  row.update({f"tire:{k}": v for k, v in r["tires"].items()})
  rows = history() + [row]
  keys = []
  for x in rows:
    keys += [k for k in x if k not in keys]
  tmp = CSV_FILE + ".tmp"
  with open(tmp, "w", newline="") as f:
    w = csv.DictWriter(f, fieldnames=keys)
    w.writeheader()
    w.writerows(rows)
  os.replace(tmp, CSV_FILE)


# ---------- weekly / monthly report ----------

def fnum(row, k):
  try:
    return float(row[k]) if row.get(k) not in (None, "") else None
  except ValueError:
    return None


def period_of(row, kind):
  """'2026-W47' / '2026-11' of a trip (its VN start time), or None."""
  try:
    d = time.strptime(row["start"][:10], "%Y-%m-%d")
  except (KeyError, TypeError, ValueError):
    return None
  if kind == "month":
    return time.strftime("%Y-%m", d)
  import datetime
  y, w, _ = datetime.date(d.tm_year, d.tm_mon, d.tm_mday).isocalendar()
  return f"{y}-W{w:02d}"


def period_label(key, kind):
  import datetime
  if kind == "month":
    y, m = key.split("-")
    return f"tháng {int(m)}/{y}"
  y, w = key.split("-W")
  mon = datetime.date.fromisocalendar(int(y), int(w), 1)
  sun = mon + datetime.timedelta(days=6)
  return f"tuần {mon:%d/%m}–{sun:%d/%m}"


def totals(rows):
  t = {"trips": 0, "km": 0.0, "min": 0.0, "kwh": 0.0, "op_km": 0.0, "dis": 0, "chg": {}, "chg_kwh": 0.0, "amb": [], "drain": []}
  for h in rows:
    km = fnum(h, "km") or 0.0
    if km >= MIN_KM:
      t["trips"] += 1
      t["km"] += km
      t["min"] += fnum(h, "minutes") or 0.0
      t["kwh"] += fnum(h, "kwh") or 0.0
      t["op_km"] += fnum(h, "op_km") or 0.0
      t["dis"] += int(fnum(h, "disengage") or 0)
      if fnum(h, "amb_avg") is not None:
        t["amb"].append((fnum(h, "amb_avg"), km))
    if h.get("charge_done_kind"):
      t["chg"][h["charge_done_kind"]] = t["chg"].get(h["charge_done_kind"], 0) + 1
      t["chg_kwh"] += fnum(h, "charge_done_kwh") or 0.0
    if (fnum(h, "park_hours") or 0) >= 6 and fnum(h, "park_per_day") is not None:
      t["drain"].append(fnum(h, "park_per_day"))
  return t


def report(rows, key, kind, prev_rows=()):
  t = totals(rows)
  if not t["trips"]:
    return None
  lines = [f"📊 Tổng kết {period_label(key, kind)}",
           f"🚗 {t['trips']} chuyến · {t['km']:.0f} km · {hm(t['min'])} lái"]
  if t["km"] > 1:
    eff = t["kwh"] / t["km"] * 100
    line = f"🔋 Tiêu thụ {t['kwh']:.1f} kWh · TB {eff:.1f} kWh/100 km"
    p = totals(prev_rows)
    if p["km"] > 20:
      d = eff - p["kwh"] / p["km"] * 100
      line += f" ({'+' if d >= 0 else ''}{d:.1f} so với {'tháng' if kind == 'month' else 'tuần'} trước)"
    lines.append(line)
  if t["chg"]:
    n = " · ".join(f"{v} lần {k}" for k, v in sorted(t["chg"].items(), reverse=True))
    line = f"⚡ Sạc {n} · {t['chg_kwh']:.0f} kWh vào pin"
    price = fnum(tg_conf(), "CHARGE_PRICE_VND_KWH")
    if price:
      line += f" · ≈ {t['chg_kwh'] * price:,.0f} đ".replace(",", ".")
    lines.append(line)
  if t["km"] > 1:
    lines.append(f"🤖 openpilot lái {100 * t['op_km'] / t['km']:.0f}% quãng đường · {t['dis']} lần ngắt"
                 f" ({t['dis'] / t['km'] * 100:.0f} lần/100 km)")
  if t["amb"]:
    w = sum(k for _, k in t["amb"]) or 1
    lines.append(f"🌡 Nhiệt độ ngoài trời TB {sum(a * k for a, k in t['amb']) / w:.0f} °C")
  if t["drain"]:
    lines.append(f"🌙 Hao pin khi đỗ TB {statistics.mean(t['drain']):.1f}%/ngày")
  low = {}
  for h in rows:
    for k, v in h.items():
      if k.startswith("tire:") and v not in (None, ""):
        b = tire_bar(float(v))
        low[short(k)] = min(low.get(short(k), b), b)
  if low:
    g = lambda k: f"{low[k]:.2f}" if k in low else "—"  # noqa: E731
    lines.append(f"🛞 Lốp thấp nhất (bar): trước T {g('FL')} · P {g('FR')} | sau T {g('RL')} · P {g('RR')}")
  sohs = [fnum(h, "soh") for h in rows if fnum(h, "soh") is not None]
  if sohs:
    lines.append(f"❤️ Sức khỏe pin chính {sohs[-1]:.1f}%" + (f" (đầu kỳ {sohs[0]:.1f}%)" if sohs[0] != sohs[-1] else ""))
  return "\n".join(lines)


def due_reports(state, rows, now):
  """Reports for weeks/months that ended since the last check. The first run only sets the marks."""
  today = {"start": time.strftime("%Y-%m-%d", vn_time(now))}
  out = []
  for kind in ("week", "month"):
    cur = period_of(today, kind)
    mark = state.get(f"report_{kind}")
    if mark is None:
      state[f"report_{kind}"] = cur
      continue
    if mark == cur:
      continue
    keys = sorted({period_of(h, kind) for h in rows if period_of(h, kind)})
    done = [k for k in keys if mark <= k < cur]
    for k in done[-1:]:  # only the last finished period, never a backlog
      prev = [k2 for k2 in keys if k2 < k]
      text = report([h for h in rows if period_of(h, kind) == k], k, kind,
                    [h for h in rows if prev and period_of(h, kind) == prev[-1]])
      if text:
        out.append(text)
    state[f"report_{kind}"] = cur
  return out


# ---------- Telegram ----------

def tg_conf():
  conf = {}
  try:
    with open(ENV_FILE) as f:
      for line in f:
        if "=" in line and not line.lstrip().startswith("#"):
          k, v = line.strip().split("=", 1)
          conf[k.strip()] = v.strip().strip('"')
  except OSError:
    pass
  return conf


def tg_call(method, _timeout=15, **params):
  token = tg_conf().get("TELEGRAM_TOKEN")
  if not token:
    raise RuntimeError(f"no TELEGRAM_TOKEN in {ENV_FILE}")
  data = urllib.parse.urlencode(params).encode()
  with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/{method}", data=data, timeout=_timeout) as resp:
    return json.load(resp)


def tg_photo(chat, path, caption=""):
  """sendPhoto with a multipart body (urllib has no helper for it)."""
  token = tg_conf().get("TELEGRAM_TOKEN")
  boundary = f"----vf{time.time_ns()}"
  with open(path, "rb") as f:
    img = f.read()
  parts = []
  for k, v in (("chat_id", str(chat)), ("caption", caption)):
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
  parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="{os.path.basename(path)}"\r\n'
               f'Content-Type: image/jpeg\r\n\r\n'.encode() + img + b"\r\n")
  parts.append(f"--{boundary}--\r\n".encode())
  req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendPhoto", data=b"".join(parts),
                               headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
  with urllib.request.urlopen(req, timeout=60) as resp:
    return json.load(resp)


def queue(text):
  os.makedirs(OUTBOX, exist_ok=True)
  with open(f"{OUTBOX}/{time.time():.0f}.txt", "w") as f:
    f.write(text)


def flush_outbox():
  chat = tg_conf().get("TELEGRAM_CHAT_ID")
  if not chat:
    return
  for path in sorted(glob.glob(f"{OUTBOX}/*.txt")):
    with open(path) as f:
      text = f.read()
    try:
      tg_call("sendMessage", chat_id=chat, text=text, disable_web_page_preview="true")
    except Exception as e:
      log(f"telegram send failed, will retry: {type(e).__name__}")
      return
    os.remove(path)
    log(f"sent {os.path.basename(path)}")


# ---------- Telegram commands ----------
# Only the chat in telegram.env is obeyed. A command older than CMD_MAX_AGE_S (sent while the
# comma was off) is ignored, so a photo is never taken hours later.
CMD_MAX_AGE_S = 180
SNAP_TIMEOUT_S = 60
COMMANDS = [("anh", "Chụp ảnh camera trước và trong xe (xe đã tắt máy)"), ("xe", "Pin, chỗ đỗ, lốp của chuyến gần nhất"),
            ("help", "Các lệnh")]
SNAP_CODE = """
# Like openpilot's system/camerad/snapshot.py snapshot(), but always takes the driver camera too:
# RecordFront only controls recording/uploading driver video, the camera itself always runs.
# One still frame per request, nothing is recorded or uploaded.
import subprocess, sys, time
from openpilot.common.params import Params
from openpilot.selfdrive.selfdrived.alertmanager import set_offroad_alert
from openpilot.system.camerad.snapshot import get_snapshots, jpeg_write
from openpilot.system.manager.process_config import managed_processes
params = Params()
if not params.get_bool("IsOffroad") or params.get_bool("IsTakingSnapshot"):
  sys.exit(2)
if subprocess.run(["pgrep", "camerad"], capture_output=True).returncode == 0:
  sys.exit(2)
params.put_bool("IsTakingSnapshot", True, block=True)
set_offroad_alert("Offroad_IsTakingSnapshot", True)
try:
  time.sleep(2.0)
  managed_processes["camerad"].start()
  road, driver = get_snapshots("wideRoadCameraState", "driverCameraState")
finally:
  managed_processes["camerad"].stop()
  params.put_bool("IsTakingSnapshot", False, block=True)
  set_offroad_alert("Offroad_IsTakingSnapshot", False)
if road is None:
  sys.exit(2)
jpeg_write(sys.argv[1] + "/snap_road.jpg", road)
if driver is not None:
  jpeg_write(sys.argv[1] + "/snap_driver.jpg", driver)
"""


def take_snapshot():
  """Paths of the JPEGs, or an error text. openpilot's snapshot() starts camerad itself (offroad only)
  and can wait forever if the camera does not come up, so it runs in its own process with a timeout."""
  import subprocess
  for f in glob.glob(f"{HOME}/snap_*.jpg"):
    os.remove(f)
  env = dict(os.environ, PYTHONPATH="/data/openpilot")
  try:
    res = subprocess.run([sys.executable, "-c", SNAP_CODE, HOME], cwd=HOME, env=env, timeout=SNAP_TIMEOUT_S,
                         capture_output=True, text=True)
  except subprocess.TimeoutExpired:
    subprocess.run(["pkill", "-f", "^./camerad"], check=False)
    try:  # snapshot() was cut before its own cleanup
      from openpilot.common.params import Params
      Params().put_bool("IsTakingSnapshot", False)
      Params().remove("Offroad_IsTakingSnapshot")
    except Exception:
      pass
    return "Không chụp được: camera không phản hồi."
  if res.returncode != 0:
    log(f"snapshot failed: {res.returncode} {res.stdout[-200:]} {res.stderr[-300:]}")
    return "Không chụp được: camera đang bận (comma đang dùng camera)."
  return sorted(glob.glob(f"{HOME}/snap_*.jpg"), reverse=True)  # road first


def cmd_xe():
  rows = history()
  if not rows:
    return "Chưa có chuyến nào."
  h = rows[-1]
  f = lambda k: fnum(h, k)  # noqa: E731
  lines = [f"🚗 Chuyến gần nhất: {h.get('start', '—')} · {fmt(f('km'))} km"]
  soe = f" ({f('soe_end'):.1f} kWh)" if f("soe_end") is not None else ""
  lines.append(f"🔋 Pin lúc tắt máy: {pct(f('soc_end'))}%{soe}, còn {pct(f('range_end'))} km")
  if h.get("chg_ongoing") == "True":
    lines.append(f"⚡ Lúc đó đang sạc {h.get('chg_kind', '')} (xe báo còn ~{pct(f('chg_remain_min'))} phút)")
  tires = {short(k): tire_bar(float(v)) for k, v in h.items() if k.startswith("tire:") and v not in (None, "")}
  if tires:
    g = lambda k: f"{tires[k]:.2f}" if k in tires else "—"  # noqa: E731
    lines.append(f"🛞 Lốp (bar): trước T {g('FL')} · P {g('FR')} | sau T {g('RL')} · P {g('RR')}")
  where = maps(f("lat"), f("lon"))
  if where:
    lines.append(f"🅿️ Đỗ xe: {where}")
  return "\n".join(lines)


def handle_command(text, chat):
  cmd = text.strip().split()[0].split("@")[0].lstrip("/").lower() if text.strip() else ""
  if cmd in ("anh", "ảnh", "photo", "snap"):
    if is_onroad():
      return "🚗 Xe đang chạy: chỉ chụp được khi xe đã tắt máy (comma còn bật)."
    tg_call("sendMessage", chat_id=chat, text="📷 Đang chụp, chờ khoảng 10 giây…")
    res = take_snapshot()
    if isinstance(res, str):
      return res
    rows = history()
    where = maps(fnum(rows[-1], "lat"), fnum(rows[-1], "lon")) if rows else None
    stamp = time.strftime("%H:%M %d/%m", vn_time(time.time()))
    for i, path in enumerate(res):
      cap = ("Camera trước" if "road" in path else "Camera trong xe") + f" · {stamp}"
      if i == 0 and where:
        cap += f"\n🅿️ {where}"
      tg_photo(chat, path, cap)
    return None
  if cmd == "xe":
    return cmd_xe()
  return "Các lệnh:\n" + "\n".join(f"/{c} – {d}" for c, d in COMMANDS)


def poll_commands(state, wait_s):
  """Long-poll Telegram for commands for up to wait_s (this is also the loop's pause)."""
  chat = str(tg_conf().get("TELEGRAM_CHAT_ID", ""))
  if not chat:
    time.sleep(wait_s)
    return
  if not state.get("tg_commands_set"):
    tg_call("setMyCommands", commands=json.dumps([{"command": c, "description": d} for c, d in COMMANDS]))
    state["tg_commands_set"] = True
    save_json(STATE_FILE, state)
  res = tg_call("getUpdates", _timeout=wait_s + 15, offset=state.get("tg_offset", 0), timeout=int(wait_s),
                allowed_updates=json.dumps(["message"]))
  for u in res.get("result", []):
    state["tg_offset"] = u["update_id"] + 1
    save_json(STATE_FILE, state)
    m = u.get("message") or {}
    if str(m.get("chat", {}).get("id")) != chat or not m.get("text"):
      continue  # only the owner's chat
    if time.time() - m.get("date", 0) > CMD_MAX_AGE_S:
      log(f"command ignored (too old): {m['text'][:20]}")
      continue
    log(f"command: {m['text'][:20]}")
    try:
      reply = handle_command(m["text"], chat)
    except Exception as e:
      log(f"command error: {type(e).__name__}: {e}")
      reply = "Lỗi khi chạy lệnh, xem log trên comma."
    if reply:
      tg_call("sendMessage", chat_id=chat, text=reply, disable_web_page_preview="true")


def setup():
  res = tg_call("getUpdates")
  chats = {u["message"]["chat"]["id"]: u["message"]["chat"].get("first_name") or u["message"]["chat"].get("title")
           for u in res.get("result", []) if "message" in u}
  if not chats:
    print("No messages yet: send any message to your bot in Telegram, then run setup again.")
    return
  chat_id = list(chats)[-1]
  lines = [l for l in open(ENV_FILE).read().splitlines() if not l.startswith("TELEGRAM_CHAT_ID")]
  lines.append(f"TELEGRAM_CHAT_ID={chat_id}")
  with open(ENV_FILE, "w") as f:
    f.write("\n".join(lines) + "\n")
  print(f"chat id saved for {chats[chat_id]}")


# ---------- loop ----------

def routes():
  names = {os.path.basename(p).rsplit("--", 1)[0] for p in glob.glob(f"{REALDATA}/*--*--*")}
  return sorted(names, key=lambda n: max(os.path.getmtime(p) for p in segments(n)))


def is_onroad():
  try:
    with open("/data/params/d/IsOnroad") as f:
      return f.read().strip() == "1"
  except OSError:
    return False


def process(route):
  series, speed = read_route(route)
  if not series and not speed:
    return None
  r = summarize(route, series, speed)
  hist = [h for h in history() if h.get("route") != route]
  last = hist[-1] if hist else {}
  num = lambda k: float(last[k]) if last.get(k) not in (None, "") else None  # noqa: E731
  if last.get("chg_ongoing") == "True" and r.get("soc_start") is not None:
    if num("chg_soc_start") is not None and r["soc_start"] > num("chg_soc_start"):
      r["prev_charge"] = {"kind": last.get("chg_kind"), "start": last.get("chg_start"), "soc_start": num("chg_soc_start"),
                          "soc_now": r["soc_start"], "max_kw": num("chg_max_kw"), "charger_kw": num("chg_charger_kw"),
                          "kwh_per_pct": num("chg_kwh_per_pct"), "lat": num("chg_lat"), "lon": num("chg_lon")}
      if num("chg_soe_start") is not None and r.get("soe_start") is not None and r["soe_start"] >= num("chg_soe_start"):
        r["prev_charge"]["kwh_bms"] = r["soe_start"] - num("chg_soe_start")
  elif r.get("start_ts") and num("end_ts") and num("soc_end") is not None and r.get("soc_start") is not None:
    # parked since the last drive, no charge recorded: how much did the battery lose?
    hours = (r["start_ts"] - num("end_ts")) / 3600.0
    drain = num("soc_end") - r["soc_start"]
    if hours >= PARK_MIN_H and drain > -0.5:  # a rise = charged without the comma on (e.g. home AC): skip
      r["park"] = {"hours": hours, "drain_pct": max(0.0, drain), "per_day": max(0.0, drain) / hours * 24}
  # a finished charge, for the weekly/monthly report
  done = r.get("prev_charge") or next((c for c in r.get("charges", []) if not c["ongoing"]), None)
  if done:
    r["charge_done_kind"] = done["kind"]
    if r.get("prev_charge"):
      r["charge_done_kwh"] = done.get("kwh_bms") or ((done["soc_now"] - done["soc_start"]) * done["kwh_per_pct"] if done.get("kwh_per_pct") else None)
      added = done["soc_now"] - done["soc_start"]
    else:
      r["charge_done_kwh"] = done.get("kwh_bms", done.get("kwh"))
      added = (done["soc_end"] - done["soc_start"]) if done["soc_end"] is not None and done["soc_start"] is not None else None
    r["charge_done_cap_kwh"] = capacity_kwh(done.get("kwh_bms"), added)
  warn = alerts(r, hist)
  append_csv(r)
  if r.get("km", 0) < MIN_KM and not warn and not r.get("charges") and not r.get("prev_charge"):  # parked / car only switched on: log it, do not message
    log(f"{route}: {r.get('km', 0):.1f} km, not sent")
    return None, r
  return message(r, warn), r


def end_state(route, r):
  """What the car was doing when the comma stopped recording, for the awake check."""
  c = r["charges"][-1] if r.get("charges") and r["charges"][-1]["ongoing"] else None
  return {"route": route, "t": max(os.path.getmtime(p) for p in segments(route)),
          "camp": bool(r.get("camp_end")), "charging": c is not None,
          "charge_left_min": (c.get("remain_min") or 0) if c else 0, "soc": r.get("soc_end")}


def hm(minutes):
  minutes = int(round(minutes))
  d, rest = divmod(minutes, 1440)
  h, m = divmod(rest, 60)
  if d:
    return f"{d} ngày {h} giờ" if h else f"{d} ngày"
  if h:
    return f"{h} giờ {m} phút" if m else f"{h} giờ"
  return f"{m} phút"


def awake_check(now, volts, end, aw):
  """Reminder text (or None) for a car left awake. end: end_state of the last route.
  aw: this check's own state {"since", "last", "count"}, updated in place."""
  if volts is None or not end or end.get("slept"):
    return None  # once asleep, a later wake-up (scheduled charge, app) is not "left on"
  if volts < ASLEEP_V:
    done = aw.get("count", 0) > 0
    aw.clear()
    end["slept"] = True
    if done:
      return "✅ Xe đã ngủ (chế độ cắm trại/điều hòa đã tắt)."
    return None
  if volts < AWAKE_V:
    return None
  aw.setdefault("since", now)
  if aw.get("count", 0) >= MAX_REMINDERS:
    return None
  mins = (now - end["t"]) / 60.0
  if end["camp"]:
    first = CAMP_REMIND_MIN + (end["charge_left_min"] if end["charging"] else 0)
  else:
    first = AWAKE_REMIND_MIN
  due = first if not aw.get("count") else (aw["last"] - end["t"]) / 60.0 + REMIND_EVERY_MIN
  if mins < due or now - aw["since"] < 60:  # needs 1 min of awake readings, not a single spike
    return None
  aw["last"], aw["count"] = now, aw.get("count", 0) + 1
  soc = f" Pin lúc tắt máy {pct(end['soc'])}%." if end.get("soc") is not None else ""
  last = " Đây là lần nhắc cuối." if aw["count"] == MAX_REMINDERS else ""
  if end["camp"]:
    return (f"⛺ Chế độ cắm trại vẫn bật, đã {hm(mins)} từ lúc tắt máy.{soc}"
            " Nếu đã rời xe, tắt trong app VinFast." + last)
  return (f"🟠 Xe vẫn chưa ngủ {hm(mins)} sau khi tắt máy (12V {volts:.1f} V).{soc}"
          " Có thể còn bật điều hòa/cắm trại, hoặc cửa/cốp chưa đóng." + last)


def car_volts(sock):
  """Car 12V from the pandas (pandaStates, mV), or None. The socket keeps only the latest message."""
  import cereal.messaging as messaging
  msg = messaging.recv_one(sock)  # waits up to the socket timeout
  if msg is None or time.monotonic() - msg.logMonoTime * 1e-9 > 10:
    return None
  vs = [p.voltage for p in msg.pandaStates if p.voltage > 0]
  return max(vs) / 1000.0 if vs else None


def loop():
  os.makedirs(HOME, exist_ok=True)
  # never sit in /data/openpilot: the boot-time update swap deletes it under us
  os.chdir(HOME)
  state = load_json(STATE_FILE, None)
  if state is None:  # first run: do not report the backlog
    state = {"done": routes()}
    save_json(STATE_FILE, state)
  sock = None
  aw = {}
  last_poll_err = None
  while True:
    try:
      if sock is None:
        import cereal.messaging as messaging
        sock = messaging.sub_sock("pandaStates", conflate=True, timeout=2000)
      if is_onroad():
        aw.clear()
      else:
        now = time.time()
        for route in routes():
          if route in state["done"]:
            continue
          if now - max(os.path.getmtime(p) for p in segments(route)) < ROUTE_IDLE_S:
            continue
          log(f"summarizing {route}")
          text, r = process(route) or (None, None)
          if text:
            queue(text)
          if r is not None:
            state["end"] = end_state(route, r)
            aw.clear()
          state["done"] = (state["done"] + [route])[-500:]
          save_json(STATE_FILE, state)
          drop_cache(route)
        reports = due_reports(state, history(), now)
        for text in reports:
          queue(text)
        if reports or "report_week" not in state or "report_month" not in state:
          save_json(STATE_FILE, state)
        slept = (state.get("end") or {}).get("slept")
        note = awake_check(now, car_volts(sock), state.get("end"), aw)
        if (state.get("end") or {}).get("slept") != slept:
          save_json(STATE_FILE, state)
        if note:
          log(f"awake check: {note}")
          queue(note)
        flush_outbox()
    except Exception as e:
      log(f"loop error: {type(e).__name__}: {e}")
    try:
      poll_commands(state, LOOP_S)  # waits up to LOOP_S, answering commands meanwhile
    except Exception as e:
      err = f"telegram poll: {type(e).__name__}"
      if err != last_poll_err:  # offline: log once, not every 20 s
        log(err)
      last_poll_err = err
      time.sleep(LOOP_S)
    else:
      last_poll_err = None


def main():
  cmd = sys.argv[1] if len(sys.argv) > 1 else "loop"
  if cmd == "loop":
    loop()
  elif cmd == "route":
    series, speed = read_route(sys.argv[2])
    r = summarize(sys.argv[2], series, speed)
    print(json.dumps(r, indent=1, default=str))
    print(message(r, alerts(r, history())))
  elif cmd == "report":  # trip_logger.py report week|month [key]
    kind = sys.argv[2] if len(sys.argv) > 2 else "week"
    rows = history()
    keys = sorted({period_of(h, kind) for h in rows if period_of(h, kind)})
    key = sys.argv[3] if len(sys.argv) > 3 else keys[-1]
    prev = [k for k in keys if k < key]
    print(report([h for h in rows if period_of(h, kind) == key], key, kind,
                 [h for h in rows if prev and period_of(h, kind) == prev[-1]]))
  elif cmd == "setup":
    setup()
  elif cmd == "test":
    print(tg_call("sendMessage", chat_id=tg_conf()["TELEGRAM_CHAT_ID"], text="✅ comma trip logger: kết nối Telegram OK")["ok"])
  else:
    print(__doc__)


if __name__ == "__main__":
  main()
