# -*- coding: utf-8 -*-
"""PoE1 누적 플레이타임 계산기

1) 이 PC: PoE1 클라이언트 로그(KakaoClient.txt / Client.txt)와 Steam 기록을 찾아 합산
2) 다른 계정: 그 PC에서 가져온 로그 파일을 직접 골라 계산하거나, Steam 계정(공개 프로필)을 조회

실행:  python poe1_playtime.py            (창으로 실행)
       python poe1_playtime.py --scan     (이 PC 검색 결과를 글자로 출력)
       python poe1_playtime.py --log 파일경로
       python poe1_playtime.py --steam 프로필주소 --key API키
"""
import json
import os
import re
import string
import sys
import threading
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime

POE1_STEAM_APPID = "238960"
IDLE_LIMIT_SEC = 10 * 60  # 로그가 이만큼 넘게 끊기면 자리 비움으로 본다

LINE_RX = re.compile(rb"^(\d{4}/\d\d/\d\d \d\d:\d\d:\d\d) \d+ \w+ \[\w+ Client (\d+)\]")
OPEN_RX = re.compile(rb"^(\d{4}/\d\d/\d\d \d\d:\d\d:\d\d) \*{5} .*LOG FILE OPENING")


# ---------------------------------------------------------------- 표시 도우미
def fmt_hours(sec):
    h = sec / 3600
    d = sec / 86400
    return f"{h:,.1f}시간 (약 {d:,.1f}일)"


# ---------------------------------------------------------------- 로그 분석
def analyze_log(path, progress=None):
    """클라이언트 로그 하나를 읽어 실행 구간(세션)별 시간을 낸다.

    세션 = 같은 클라이언트 프로세스 번호가 이어지는 줄들.
    실행 시간 = 세션 첫 줄 ~ 마지막 줄.
    활동 시간 = 실행 시간에서 로그가 10분 넘게 끊긴 구간을 뺀 것.
    """
    size = os.path.getsize(path)
    sessions = []  # [시작, 끝, 활동초]
    cur_pid = None
    last_t = None
    done = 0
    next_report = 0
    with open(path, "rb") as fh:
        for raw in fh:
            done += len(raw)
            if progress and done >= next_report:
                progress(done / size)
                next_report = done + size // 100
            m = LINE_RX.match(raw)
            if not m:
                mo = OPEN_RX.match(raw)
                if mo:  # 새로 실행됨: 다음 줄부터 새 세션
                    cur_pid = None
                continue
            ts, pid = m.group(1), m.group(2)
            try:
                t = datetime.strptime(ts.decode(), "%Y/%m/%d %H:%M:%S")
            except ValueError:
                continue
            if pid != cur_pid or not sessions:
                sessions.append([t, t, 0.0])
                cur_pid = pid
            else:
                gap = (t - last_t).total_seconds()
                if 0 < gap <= IDLE_LIMIT_SEC:
                    sessions[-1][2] += gap
                sessions[-1][1] = t
            last_t = t
    if progress:
        progress(1.0)

    run = sum((e - s).total_seconds() for s, e, _ in sessions)
    active = sum(a for _, _, a in sessions)
    by_year = defaultdict(lambda: [0.0, 0.0, 0])
    for s, e, a in sessions:
        y = by_year[s.year]
        y[0] += (e - s).total_seconds()
        y[1] += a
        y[2] += 1
    return {
        "path": path,
        "sessions": len(sessions),
        "first": sessions[0][0] if sessions else None,
        "last": sessions[-1][1] if sessions else None,
        "run": run,
        "active": active,
        "by_year": dict(sorted(by_year.items())),
    }


def report_log(r):
    out = [f"■ 로그 파일: {r['path']}"]
    if not r["sessions"]:
        out.append("  PoE 클라이언트 기록이 없습니다.")
        return "\n".join(out)
    out.append(f"  기록 기간 : {r['first']:%Y-%m-%d} ~ {r['last']:%Y-%m-%d}  (실행 {r['sessions']:,}회)")
    out.append(f"  게임 실행 시간 : {fmt_hours(r['run'])}   ← Steam과 같은 기준(켜져 있던 시간)")
    out.append(f"  활동 시간     : {fmt_hours(r['active'])}   ← 10분 넘게 아무 기록 없는 구간 제외")
    out.append("  연도별 (실행 / 활동 / 횟수):")
    for y, (run, act, n) in r["by_year"].items():
        out.append(f"    {y}년  {run/3600:8,.1f}시간 / {act/3600:8,.1f}시간 / {n:,}회")
    return "\n".join(out)


# ---------------------------------------------------------------- 이 PC 검색
def drives():
    return [f"{c}:\\" for c in string.ascii_uppercase if os.path.exists(f"{c}:\\")]


def steam_roots():
    roots = set()
    try:
        import winreg

        for hive, key, name in (
            (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
        ):
            try:
                with winreg.OpenKey(hive, key) as k:
                    roots.add(os.path.normpath(winreg.QueryValueEx(k, name)[0]))
            except OSError:
                pass
    except ImportError:
        pass
    for d in drives():
        for p in ("Program Files (x86)\\Steam", "Program Files\\Steam", "Steam"):
            if os.path.isdir(d + p):
                roots.add(os.path.normpath(d + p))
    uniq = {}
    for r in roots:  # 같은 폴더가 대소문자·슬래시만 달리 들어오는 경우 하나로
        uniq.setdefault(os.path.normcase(os.path.realpath(r)), r)
    return sorted(uniq.values())


def steam_libraries(roots):
    libs = set(roots)
    for r in roots:
        vdf = os.path.join(r, "steamapps", "libraryfolders.vdf")
        if os.path.isfile(vdf):
            with open(vdf, encoding="utf-8", errors="replace") as fh:
                for p in re.findall(r'"path"\s+"([^"]+)"', fh.read()):
                    libs.add(os.path.normpath(p.replace("\\\\", "\\")))
    return sorted(libs)


def find_poe1_logs():
    """PoE1 로그 후보. PoE2('Path of Exile 2', 'Path of Exile2') 폴더는 제외."""
    dirs = set()
    for d in drives():
        for p in (
            "Daum Games\\Path of Exile",
            "Program Files (x86)\\Daum Games\\Path of Exile",
            "Program Files\\Daum Games\\Path of Exile",
            "Kakao Games\\Path of Exile",
            "Program Files (x86)\\Grinding Gear Games\\Path of Exile",
            "Program Files\\Grinding Gear Games\\Path of Exile",
            "Grinding Gear Games\\Path of Exile",
            "Games\\Path of Exile",
            "Path of Exile",
        ):
            dirs.add(os.path.normpath(d + p))
    for lib in steam_libraries(steam_roots()):
        dirs.add(os.path.join(lib, "steamapps", "common", "Path of Exile"))
    found = []
    for d in sorted(dirs):
        logdir = os.path.join(d, "logs")
        if not os.path.isdir(logdir):
            continue
        for name in ("KakaoClient.txt", "Client.txt"):
            f = os.path.join(logdir, name)
            if os.path.isfile(f) and os.path.getsize(f) > 0:
                key = os.path.normcase(os.path.realpath(f))
                if key not in {os.path.normcase(os.path.realpath(x)) for x in found}:
                    found.append(f)
    return found


def steam_local_playtime():
    """이 PC에 로그인했던 Steam 계정들의 PoE1 플레이 시간(분)을 Steam 설정 파일에서 읽는다."""
    res = []
    for r in steam_roots():
        ud = os.path.join(r, "userdata")
        if not os.path.isdir(ud):
            continue
        for uid in os.listdir(ud):
            cfg = os.path.join(ud, uid, "config", "localconfig.vdf")
            if not os.path.isfile(cfg):
                continue
            with open(cfg, encoding="utf-8", errors="replace") as fh:
                text = fh.read()
            m = re.search(r'"%s"\s*\{([^{}]*)\}' % POE1_STEAM_APPID, text)
            if m:
                pm = re.search(r'"Playtime"\s+"(\d+)"', m.group(1))
                if pm:
                    res.append((uid, int(pm.group(1))))
                    continue
            res.append((uid, None))
    return res


def scan_this_pc(progress=None, say=print):
    say("이 PC에서 PoE1 기록을 찾는 중...\n")
    logs = find_poe1_logs()
    total_run = total_active = 0.0
    if not logs:
        say("PoE1 클라이언트 로그를 찾지 못했습니다. '로그 파일 고르기'로 직접 지정해 보세요.\n")
    for i, f in enumerate(logs):
        say(f"읽는 중: {f}  ({os.path.getsize(f)/1e6:,.0f}MB)")
        r = analyze_log(f, progress)
        say(report_log(r) + "\n")
        total_run += r["run"]
        total_active += r["active"]

    steam = steam_local_playtime()
    steam_min = 0
    say("■ Steam (이 PC에 로그인했던 계정)")
    if not steam:
        say("  Steam 계정 기록이 없습니다.")
    for uid, minutes in steam:
        sid64 = int(uid) + 76561197960265728
        if minutes is None:
            say(f"  계정 {sid64}: PoE1 기록 없음")
        else:
            steam_min += minutes
            say(f"  계정 {sid64}: {fmt_hours(minutes*60)}")
    say("")

    say("=" * 60)
    if logs:
        say(f"클라이언트 로그 합계  실행 {fmt_hours(total_run)} / 활동 {fmt_hours(total_active)}")
    if steam_min:
        say(f"Steam 기록 합계      {fmt_hours(steam_min*60)}")
        say("※ Steam으로 실행한 경우 같은 시간이 로그와 Steam 양쪽에 잡히므로 둘 중 큰 값을 보세요.")
    say("※ 로그는 처음 생긴 날(또는 마지막으로 지운 날) 이후만 남습니다. 그 전 시간은 셀 수 없습니다.")
    say("※ 한 PC에서 여러 계정으로 접속했다면 로그에는 모두 합쳐져 있습니다.")


# ---------------------------------------------------------------- Steam 계정 조회
def http_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "poe1-playtime/1.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def resolve_steamid(text, key):
    text = text.strip().rstrip("/")
    m = re.search(r"/profiles/(\d{17})", text) or re.fullmatch(r"(\d{17})", text)
    if m:
        return m.group(1)
    m = re.search(r"/id/([^/?#]+)", text)
    vanity = m.group(1) if m else text
    q = urllib.parse.urlencode({"key": key, "vanityurl": vanity})
    j = http_json(f"https://api.steampowered.com/ISteamUser/ResolveVanityURL/v1/?{q}")
    if j.get("response", {}).get("success") != 1:
        raise ValueError(f"'{vanity}' Steam 계정을 찾지 못했습니다.")
    return j["response"]["steamid"]


def steam_account_playtime(profile, key, say=print):
    sid = resolve_steamid(profile, key)
    q = urllib.parse.urlencode(
        {"key": key, "steamid": sid, "include_played_free_games": 1, "include_appinfo": 0}
    )
    j = http_json(f"https://api.steampowered.com/IPlayerService/GetOwnedGames/v1/?{q}")
    games = j.get("response", {}).get("games")
    say(f"■ Steam 계정 {sid}")
    if games is None:
        say("  게임 목록을 볼 수 없습니다. 그 계정의 '게임 세부 정보'가 공개로 되어 있어야 합니다.")
        return
    for g in games:
        if str(g.get("appid")) == POE1_STEAM_APPID:
            say(f"  PoE1 누적 플레이 시간: {fmt_hours(g.get('playtime_forever', 0) * 60)}")
            last = g.get("rtime_last_played")
            if last:
                say(f"  마지막 플레이: {datetime.fromtimestamp(last):%Y-%m-%d}")
            return
    say("  이 계정의 Steam 기록에는 PoE1이 없습니다 (Steam 밖에서만 했다면 여기 잡히지 않습니다).")


# ---------------------------------------------------------------- 창
def run_gui():
    import tkinter as tk
    from tkinter import filedialog, ttk

    root = tk.Tk()
    root.title("PoE1 누적 플레이타임")
    root.geometry("860x640")

    top = ttk.Frame(root, padding=8)
    top.pack(fill="x")
    btn_scan = ttk.Button(top, text="이 PC에서 찾기")
    btn_file = ttk.Button(top, text="로그 파일 고르기 (다른 PC/계정)")
    btn_scan.pack(side="left")
    btn_file.pack(side="left", padx=6)

    sf = ttk.LabelFrame(root, text="Steam 계정 조회 (Steam으로 플레이한 계정만)", padding=8)
    sf.pack(fill="x", padx=8)
    ttk.Label(sf, text="프로필 주소 또는 ID").grid(row=0, column=0, sticky="w")
    e_prof = ttk.Entry(sf, width=50)
    e_prof.grid(row=0, column=1, sticky="we", padx=4)
    ttk.Label(sf, text="Steam Web API 키").grid(row=1, column=0, sticky="w")
    e_key = ttk.Entry(sf, width=50, show="*")
    e_key.grid(row=1, column=1, sticky="we", padx=4)
    btn_steam = ttk.Button(sf, text="조회")
    btn_steam.grid(row=0, column=2, rowspan=2, padx=4)
    ttk.Label(sf, text="키 받기: steamcommunity.com/dev/apikey (키는 저장하지 않습니다)").grid(
        row=2, column=0, columnspan=3, sticky="w"
    )
    sf.columnconfigure(1, weight=1)

    bar = ttk.Progressbar(root, maximum=100)
    bar.pack(fill="x", padx=8, pady=6)
    txt = tk.Text(root, wrap="word", font=("Malgun Gothic", 10))
    txt.pack(fill="both", expand=True, padx=8, pady=(0, 8))

    buttons = (btn_scan, btn_file, btn_steam)

    def say(s=""):
        root.after(0, lambda: (txt.insert("end", s + "\n"), txt.see("end")))

    def progress(p):
        root.after(0, lambda: bar.configure(value=p * 100))

    def work(fn):
        txt.delete("1.0", "end")
        for b in buttons:
            b.state(["disabled"])

        def runner():
            try:
                fn()
            except Exception as ex:  # 네트워크·파일 오류를 창에 보여 준다
                say(f"\n오류: {ex}")
            finally:
                root.after(0, lambda: [b.state(["!disabled"]) for b in buttons])

        threading.Thread(target=runner, daemon=True).start()

    def on_file():
        f = filedialog.askopenfilename(
            title="PoE1 로그 파일 (logs 폴더의 Client.txt 또는 KakaoClient.txt)",
            filetypes=[("PoE 로그", "*.txt"), ("모든 파일", "*.*")],
        )
        if f:
            work(lambda: say(report_log(analyze_log(f, progress))))

    def on_steam():
        prof, key = e_prof.get().strip(), e_key.get().strip()
        if not prof or not key:
            txt.delete("1.0", "end")
            say("프로필 주소와 API 키를 모두 넣어 주세요.")
            return
        work(lambda: steam_account_playtime(prof, key, say))

    btn_scan.configure(command=lambda: work(lambda: scan_this_pc(progress, say)))
    btn_file.configure(command=on_file)
    btn_steam.configure(command=on_steam)
    say("'이 PC에서 찾기'를 누르면 이 PC의 PoE1 기록을 모두 찾아 합산합니다.")
    root.mainloop()


def main(argv):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if "--scan" in argv:
        scan_this_pc()
    elif "--log" in argv:
        print(report_log(analyze_log(argv[argv.index("--log") + 1])))
    elif "--steam" in argv:
        steam_account_playtime(argv[argv.index("--steam") + 1], argv[argv.index("--key") + 1])
    else:
        run_gui()


if __name__ == "__main__":
    main(sys.argv[1:])
