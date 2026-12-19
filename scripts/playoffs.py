"""The playoffs page: live round board, win odds, title odds, the Mud, the sportsbook and the storylines.

compute.py calls build() once the regular season is over. Everything here comes from data/league.json plus the
posted lines in data/playoff-lines.json; nothing is fetched.

The model, in plain terms:
- This week: each starter's ESPN projection is the expected score, with a spread of 53% of the projection
  (90% for a D/ST, 40% for a kicker), which matches how far 2026 lineups actually landed from ESPN's numbers. Players whose NFL game is over count what they scored; players in a game
  count what they have plus what's left of their projection. A team's week is the sum, so the win chance of a
  matchup is a normal curve on the projected margin.
- Later weeks: a team's strength is 40% season scoring average, 30% the last four weeks and 30% this week's
  projected lineup, with the league's typical week-to-week swing around it.
- Title odds and the Mud come from simulating the rest of the bracket 20,000 times.
"""
import json
import math
import os
import random
import statistics
from datetime import datetime

N_SIMS = 20000
HOLD = 0.045  # the house cut built into posted moneylines (about -110 on a coin flip)
ROUND_NAMES = {3: ['Quarterfinals', 'Semifinals', 'Championship'], 2: ['Semifinals', 'Championship'], 1: ['Championship']}
KICKERS = set()  # filled from positions when the data has them


def phi(z):
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))


def american(p):
    """win probability -> American odds, rounded the way a book posts them"""
    p = min(max(p, 0.005), 0.995)
    raw = -100 * p / (1 - p) if p >= 0.5 else 100 * (1 - p) / p
    a = abs(raw)
    step = 5 if a < 200 else 25 if a < 500 else 50 if a < 2000 else 500
    v = int(round(a / step) * step)
    if v <= 100:
        return '-110' if p >= 0.5 else '+100'
    return f"-{v}" if raw < 0 else f"+{v}"


def book(p):
    """two-sided moneyline with the hold split across both sides"""
    return american(min(p + HOLD / 2, 0.995)), american(min(1 - p + HOLD / 2, 0.995))


def half(x):
    """spread or total on the hook so nothing pushes"""
    return math.floor(abs(x)) + 0.5


def build(D, OWN, seasons_out, owners_out, h2h, lines_path):
    CUR = D['current']
    S = D['seasons'][str(CUR)]
    reg, po = S['reg'], S['po']
    T = {t[0]: t for t in S['t']}
    WK = D['wk']
    sched = S['s']
    po_games = [g for g in sched if g[0] > reg]
    if not po_games:
        return None
    weeks = sorted({g[0] for g in po_games})
    n_rounds = max(1, round(math.log2(po))) if po > 1 else 1
    all_weeks = list(range(reg + 1, reg + 1 + n_rounds))
    rnames = ROUND_NAMES.get(n_rounds, [f'Round {i + 1}' for i in range(n_rounds)])
    round_of = {w: rnames[i] for i, w in enumerate(all_weeks)}
    po_week = D.get('poWeek')
    po_done = D.get('poDone') or 0
    owner = lambda tm: OWN[T[tm][2]]

    # ---------- team strength from the regular season ----------
    team_wk = {tm: [] for tm in T}
    for w in range(1, reg + 1):
        for g in sched:
            if g[0] == w and g[6] == 'N' and g[3] is not None and g[5] in ('H', 'A', 'T'):
                team_wk[g[1]].append(g[2])
                team_wk[g[3]].append(g[4])
    swings = [statistics.pstdev(v) for v in team_wk.values() if len(v) > 3]
    WEEK_SD = statistics.mean(swings) if swings else 21.0
    cur_proj = {}
    if po_week and str(po_week) in WK:
        for tm, v in WK[str(po_week)].items():
            cur_proj[int(tm)] = v.get('p')
    strength = {}
    for tm, pts in team_wk.items():
        if not pts:
            strength[tm] = 100.0
            continue
        ppg = sum(pts) / len(pts)
        l4 = sum(pts[-4:]) / len(pts[-4:])
        pj = cur_proj.get(tm) or ppg
        strength[tm] = 0.4 * ppg + 0.3 * l4 + 0.3 * pj

    # ---------- this week, live: who has played, what's left ----------
    nfl = D.get('nfl') or {}
    state = {}
    if nfl.get('wk') == po_week:
        for home, away, st, date, short, hs, as_, detail in nfl.get('games', []):
            state[home] = state[away] = (st, date, short, detail)

    def live_side(tm):
        """[scored, remaining mean, remaining variance, players left, every starter]"""
        v = (WK.get(str(po_week)) or {}).get(str(tm))
        if not v or 'live' not in v:
            return None
        scored = rem = var = 0.0
        left, starters = [], []
        for p in v['live']:
            name, pro, pts, proj = p[0], p[1], p[2] or 0, p[3] or 0
            pos = p[4] if len(p) > 4 else (16 if name.endswith('D/ST') else 5 if name in KICKERS else 0)
            k = 0.9 if pos == 16 else 0.4 if pos == 5 else 0.53  # calibrated: 2026 lineups missed ESPN projections by about 20 points (SD)
            st = state.get(pro, ('pre',))[0] if state else ('post' if pts else 'pre')
            scored += pts
            starters.append({'name': name, 'pts': round(pts, 2), 'proj': round(proj, 2), 'state': st})
            if st == 'post':
                continue
            r = max(proj - pts, 0) if st == 'in' else proj
            frac = (r / proj) if proj > 0 else 1
            rem += r
            var += (k * max(proj, 3)) ** 2 * frac
            left.append({'name': name, 'proj': round(r, 1), 'state': st})
        return [scored, rem, var, left, starters]

    live = {}
    if po_week:
        for g in sched:
            if g[0] != po_week or g[3] is None:
                continue
            for tm in (g[1], g[3]):
                ls = live_side(tm)
                if ls:
                    live[tm] = ls

    # a lineup with empty or zero-projection slots before its games start is usually a manager mid-edit, not a
    # forfeit: odds assume a full lineup at the team's usual strength, and the page flags it
    lineup_n = max((len(v[4]) for v in live.values()), default=9)
    short = {}
    for tm, L in live.items():
        set_n = sum(1 for p in L[4] if p['proj'] > 0 or p['pts'] or p['state'] != 'pre')
        if set_n < lineup_n and L[0] + L[1] < 0.8 * strength[tm]:
            short[tm] = set_n
            L[1] = max(L[1], strength[tm] - L[0])
            L[2] = max(L[2], WEEK_SD ** 2)

    # ---------- current-week games with win odds ----------
    games = []
    for wk_, h, hp, a, ap, win, tier in sched:
        if wk_ != po_week or a is None:
            continue
        if h in live and a in live:
            H, A = live[h], live[a]
            hf, af = H[0] + H[1], A[0] + A[1]
            sd = math.sqrt(H[2] + A[2]) or 0.01
            p_h = phi((hf - af) / sd) if (H[3] or A[3] or h in short or a in short) else (1.0 if H[0] > A[0] else 0.0 if H[0] < A[0] else 0.5)
            done = not H[3] and not A[3] and h not in short and a not in short
            games.append({'wk': wk_, 'tier': tier, 'h': h, 'a': a, 'hp': round(H[0], 2), 'ap': round(A[0], 2),
                          'hFin': round(hf, 1), 'aFin': round(af, 1), 'pH': round(p_h, 4), 'sd': round(sd, 1),
                          'hLeft': H[3], 'aLeft': A[3], 'hN': len(H[4]), 'aN': len(A[4]),
                          'hDone': [p for p in H[4] if p['state'] == 'post'], 'aDone': [p for p in A[4] if p['state'] == 'post'],
                          'final': done or win in ('H', 'A', 'T'), 'win': win,
                          'short': {str(t): short[t] for t in (h, a) if t in short}})
        else:
            games.append({'wk': wk_, 'tier': tier, 'h': h, 'a': a, 'hp': hp, 'ap': ap, 'win': win, 'final': win in ('H', 'A', 'T')})

    # ---------- the bracket: who plays whom from here ----------
    first_w = all_weeks[0]
    r1 = [g for g in sched if g[0] == first_w and g[6] == 'W' and g[3] is not None]
    seed = {tm: T[tm][4] for tm in T}
    # ESPN's fixed bracket: the 1-seed side meets the 4/5 side, the 2-seed side meets the 3/6 side
    def group(g):
        return min(seed[g[1]], seed[g[3]])
    r1_sorted = sorted(r1, key=group)
    by_min = {group(g): g for g in r1}
    order = [1, 4, 3, 2] if len(r1) == 4 else sorted(by_min)
    slots = [by_min[s] for s in order if s in by_min] or r1_sorted
    winners_tiers = [g for g in sched if g[6] == 'W' and g[3] is not None]
    mud_teams = sorted({tm for g in sched if g[0] == first_w and g[6] == 'L' and g[3] is not None for tm in (g[1], g[3])},
                       key=lambda t: seed[t])

    def result(g):
        if g[5] == 'H':
            return g[1]
        if g[5] == 'A':
            return g[3]
        return None

    rng = random.Random(f"{CUR}-{po_week}-{D.get('asOf')}-{(nfl or {}).get('asOf', '')}")
    title = {tm: 0 for tm in T}
    reach = {r: {tm: 0 for tm in T} for r in range(n_rounds + 1)}
    mud_lose = {tm: 0 for tm in mud_teams}
    hi_cnt = {tm: 0 for tm in T}
    lo_cnt = {tm: 0 for tm in T}
    clench_cnt = 0
    margins = []
    sched_by_wk = {}
    for g in winners_tiers:
        sched_by_wk.setdefault(g[0], []).append(g)
    mud_done = {tm: 0.0 for tm in mud_teams}
    for g in sched:
        if g[0] > reg and g[0] <= po_done and g[3] is not None:
            for tm, pts in ((g[1], g[2]), (g[3], g[4])):
                if tm in mud_done:
                    mud_done[tm] += pts or 0
    cur_games_w = [g for g in sched if g[0] == po_week and g[6] == 'W' and g[3] is not None]

    def draw_week(tm):
        return rng.gauss(strength[tm], WEEK_SD)

    def draw_live(tm):
        L = live[tm]
        return L[0] + rng.gauss(L[1], math.sqrt(L[2])) if L[2] > 0 else L[0] + L[1]

    for _ in range(N_SIMS):
        wk_score = {}
        if po_week:
            for tm in live:
                wk_score[tm] = draw_live(tm)
        # round by round
        alive_pairs = []
        winners = []
        for ri, w in enumerate(all_weeks):
            if ri == 0:
                pairs = [(g[1], g[3], g) for g in slots]
            else:
                actual = [g for g in sched_by_wk.get(w, []) if g[1] in prev and g[3] in prev]
                if actual and len(actual) * 2 == len(prev):
                    pairs = [(g[1], g[3], g) for g in actual]
                else:
                    pairs = [(prev[i], prev[i + 1], None) for i in range(0, len(prev) - 1, 2)]
            nxt = []
            for h, a, g in pairs:
                reach[ri][h] += 1
                reach[ri][a] += 1
                won = result(g) if g is not None and g[0] <= po_done else None
                if won is None:
                    if w == po_week and h in wk_score and a in wk_score:
                        hs, as_ = wk_score[h], wk_score[a]
                    else:
                        hs, as_ = draw_week(h), draw_week(a)
                    won = h if hs >= as_ else a
                nxt.append(won)
            prev = nxt
        champ = prev[0] if prev else None
        if champ is not None:
            title[champ] += 1
            reach[n_rounds][champ] += 1
        # round-1 week props
        if po_week and wk_score:
            hi = max(wk_score, key=wk_score.get)
            lo = min(wk_score, key=wk_score.get)
            hi_cnt[hi] += 1
            lo_cnt[lo] += 1
            ms = []
            for g in cur_games_w:
                if g[1] in wk_score and g[3] in wk_score:
                    ms.append(abs(wk_score[g[1]] - wk_score[g[3]]))
            if ms:
                margins.append(max(ms))
                if min(ms) < 5:
                    clench_cnt += 1
        # the Mud: lowest total over every playoff week
        if mud_teams:
            tot = {}
            for tm in mud_teams:
                t_ = mud_done[tm]
                for w in all_weeks:
                    if w <= po_done:
                        continue
                    t_ += wk_score[tm] if (w == po_week and tm in wk_score) else draw_week(tm)
                tot[tm] = t_
            mud_lose[min(tot, key=tot.get)] += 1

    n = float(N_SIMS)
    odds = {}
    for tm in T:
        if reach[0][tm]:
            odds[tm] = {f'r{r}': round(reach[r][tm] / n, 4) for r in range(n_rounds + 1)}
            odds[tm]['champ'] = round(title[tm] / n, 4)

    margins.sort()  # the biggest margin of the week's bracket games, one per simulation
    blow_med = margins[len(margins) // 2] if margins else None
    prop_sim = {'clench': round(clench_cnt / n, 4) if po_week else None}

    # ---------- the Mud ----------
    mud = None
    if mud_teams:
        rows = []
        for tm in mud_teams:
            sofar = mud_done[tm] + (live[tm][0] if tm in live else 0)
            proj = mud_done[tm] + ((live[tm][0] + live[tm][1]) if tm in live else 0) + strength[tm] * len([w for w in all_weeks if w > (po_week or po_done)])
            rows.append({'tm': tm, 'sofar': round(sofar, 1), 'proj': round(proj, 1), 'pLose': round(mud_lose[tm] / n, 4)})
        rows.sort(key=lambda r: -r['pLose'])
        mud = {'rows': rows, 'weeks': len(all_weeks), 'left': len([w for w in all_weeks if w > po_done]) if not po_week else len([w for w in all_weeks if w >= po_week])}

    # ---------- the storylines ----------
    lore = []
    done_seasons = [s for s in seasons_out if s.get('done') and s.get('champ')]
    champs = [(s['year'], s['champ']['owner'], s['champ']['seed'], s['champ']['team']) for s in done_seasons]
    alive = [tm for tm in T if odds.get(tm, {}).get('champ', 0) > 0]
    if champs:
        top_seed_wins = [c for c in champs if c[2] == 1]
        top = min(alive, key=lambda t: seed[t]) if alive else None
        if not top_seed_wins and top and seed[top] == 1:
            finals_lost = sum(1 for s in done_seasons if s.get('runner') and s['runner']['seed'] == 1)
            lore.append({'k': 'The 1-seed curse', 'v': f"0 for {len(champs)}", 'tm': top,
                         'd': f"No 1 seed has ever won the Cork n' Pork{f' (two lost in the final)' if finals_lost == 2 else f' ({finals_lost} lost in the final)' if finals_lost else ''}. "
                              f"{owner(top)} gets the next crack at it: {round(odds[top]['champ'] * 100)}% title odds."})
        low = [c for c in champs if c[2] > po // 2]
        if len(low) * 2 > len(champs):
            low_alive = [t for t in alive if seed[t] > po // 2]
            p_low = sum(odds[t]['champ'] for t in low_alive)
            lore.append({'k': 'Low seeds rule', 'v': f"{len(low)} of {len(champs)}",
                         'd': f"Teams seeded {ordinal(po // 2 + 1)} or lower have won {len(low)} of {len(champs)} titles. This year's bottom half "
                              f"({', '.join(T[t][12].upper() for t in sorted(low_alive, key=lambda t: seed[t]))}) has a combined {round(p_low * 100)}% shot."})
        multi = {}
        for c in champs:
            multi[c[1]] = multi.get(c[1], 0) + 1
        if all(v == 1 for v in multi.values()) and len(champs) > 1:
            former = [t for t in alive if owner(t) in multi]
            p_rep = sum(odds[t]['champ'] for t in former)
            lore.append({'k': 'Nobody repeats', 'v': f"{len(champs)} for {len(champs)}",
                         'd': f"{len(champs)} seasons, {len(champs)} different champions. "
                              + (f"Former champs still alive: {', '.join(f'{owner(t)} ({T[t][12].upper()})' for t in former)}. "
                                 f"Odds someone becomes the first two-time champ: {round(p_rep * 100)}%. A first-time winner: {round((1 - p_rep) * 100)}%."
                                 if former else "Every former champ is out, so a first-time winner is guaranteed.")})
        # worst to first: playoff owners who finished last recently
        last_by_owner = {}
        for s in done_seasons:
            if s.get('last'):
                last_by_owner.setdefault(s['last']['owner'], []).append(s['year'])
        for t in sorted(alive, key=lambda t: seed[t]):
            yrs = [y for y in last_by_owner.get(owner(t), []) if y >= CUR - 2]
            if yrs and seed[t] <= 2:
                lore.append({'k': 'Worst to first', 'v': f"{ordinal(seed[t])} seed", 'tm': t,
                             'd': f"{owner(t)} finished dead last in {' and '.join(map(str, yrs))}. This year: {T[t][5]}-{T[t][6]} and the {ordinal(seed[t])} seed."})
                break
        # defending champion
        dc = champs[-1]
        dc_tm = next((t for t in T if owner(t) == dc[1]), None)
        if dc_tm is not None:
            if dc_tm in odds:
                lore.append({'k': 'Defending champ', 'v': f"{round(odds[dc_tm]['champ'] * 100)}%", 'tm': dc_tm,
                             'd': f"{dc[1]} won it all in {dc[0]}. Chances of going back-to-back: {round(odds[dc_tm]['champ'] * 100)}%."})
            elif mud and dc_tm in mud_teams:
                pl = next(r['pLose'] for r in mud['rows'] if r['tm'] == dc_tm)
                lore.append({'k': 'From the throne to the Mud', 'v': f"{round(pl * 100)}%", 'tm': dc_tm,
                             'd': f"{dc[1]} won the {dc[0]} title. This year {T[dc_tm][5]}-{T[dc_tm][6]}, 12th seed, and a {round(pl * 100)}% chance of losing the Mud."})

    # ---------- posted lines, graded against what's happened ----------
    posted = {}
    if os.path.exists(lines_path):
        posted = json.load(open(lines_path))
    player_pts = {}
    if po_week:
        for tm in live:
            for p in live[tm][4]:
                player_pts[p['name']] = p
    wk_games = {tuple(sorted((g['h'], g['a']))): g for g in games}
    graded = {}
    settled_now = []
    for wk_s, L in posted.items():
        w = int(wk_s)
        out = dict(L)
        gl = []
        for b in L.get('games', []):
            key = tuple(sorted((b['fav'], b['dog'])))
            g = wk_games.get(key) if w == po_week else None
            fin = next((x for x in sched if x[0] == w and x[3] is not None and tuple(sorted((x[1], x[3]))) == key), None)
            st = {}
            if fin and fin[5] in ('H', 'A', 'T') and w <= po_done:
                fp = fin[2] if fin[1] == b['fav'] else fin[4]
                dp = fin[4] if fin[1] == b['fav'] else fin[2]
                st = {'state': 'final', 'favPts': fp, 'dogPts': dp}
            elif g and 'hFin' in g:
                fav_h = g['h'] == b['fav']
                fp, dp = (g['hp'], g['ap']) if fav_h else (g['ap'], g['hp'])
                ff, df = (g['hFin'], g['aFin']) if fav_h else (g['aFin'], g['hFin'])
                pf = g['pH'] if fav_h else 1 - g['pH']
                started = (g['hN'] - len(g['hLeft'])) + (g['aN'] - len(g['aLeft'])) > 0
                playing = any(p['state'] == 'in' for p in g['hLeft'] + g['aLeft'])
                st = {'state': 'final' if g['final'] else ('live' if playing else 'underway' if started else 'pre'), 'favPts': fp, 'dogPts': dp, 'favFin': ff, 'dogFin': df,
                      'pFav': round(pf, 4),
                      'pCover': round(phi(((ff - df) - b['spread']) / g['sd']), 4) if not g['final'] else None}
            if st.get('state') == 'final':
                m = st['favPts'] - st['dogPts']
                st['ml'] = 'fav' if m > 0 else 'dog' if m < 0 else 'push'
                st['ats'] = 'fav' if m > b['spread'] else 'dog'
                if b.get('total'):
                    st['ou'] = 'over' if st['favPts'] + st['dogPts'] > b['total'] else 'under'
            gl.append({**b, **st})
        out['games'] = gl
        pl = []
        for pr in L.get('props', []):
            r = dict(pr)
            if w == po_week:
                if pr['kind'] == 'player_ou':
                    p = player_pts.get(pr['name'])
                    if p:
                        r['pts'] = p['pts']
                        r['state'] = p['state']
                        if p['pts'] > pr['line']:
                            r['res'] = 'over'
                        elif p['state'] == 'post':
                            r['res'] = 'under'
                elif pr['kind'] == 'player_h2h':
                    pa, pb = player_pts.get(pr['a']), player_pts.get(pr['b'])
                    if pa and pb:
                        r['ptsA'], r['ptsB'] = pa['pts'], pb['pts']
                        r['state'] = 'final' if pa['state'] == 'post' and pb['state'] == 'post' else 'live' if 'pre' not in (pa['state'], pb['state']) or pa['pts'] or pb['pts'] else 'pre'
                        if r['state'] == 'final':
                            r['res'] = 'a' if pa['pts'] > pb['pts'] else 'b' if pb['pts'] > pa['pts'] else 'push'
                elif pr['kind'] in ('week_high', 'week_low'):
                    fins = {g['h']: g['hFin'] for g in games if 'hFin' in g}
                    fins.update({g['a']: g['aFin'] for g in games if 'aFin' in g})
                    if fins:
                        lead = (max if pr['kind'] == 'week_high' else min)(fins, key=fins.get)
                        r['leader'] = lead
                        r['leaderFin'] = fins[lead]
                        if all(g.get('final') for g in games):
                            r['res'] = lead
                elif pr['kind'] == 'max_margin':
                    ws = [g for g in games if g['tier'] == 'W' and 'hFin' in g]
                    if ws:
                        big = max(ws, key=lambda g: abs(g['hFin'] - g['aFin']))
                        r['biggest'] = [big['h'], big['a'], round(abs(big['hFin'] - big['aFin']), 1)]
                        if any(g['final'] and abs(g['hp'] - g['ap']) > pr['line'] for g in ws):
                            r['res'] = 'over'
                        elif all(g['final'] for g in ws):
                            r['res'] = 'under'
                elif pr['kind'] == 'any_close':
                    ws = [g for g in games if g['tier'] == 'W' and 'hFin' in g]
                    if ws:
                        closest = min(ws, key=lambda g: abs(g['hFin'] - g['aFin']))
                        r['closest'] = [closest['h'], closest['a'], round(abs(closest['hFin'] - closest['aFin']), 1)]
                        if any(g['final'] and abs(g['hp'] - g['ap']) < pr['under'] for g in ws):
                            r['res'] = 'yes'
                        elif all(g['final'] for g in ws):
                            r['res'] = 'no'
            # once a prop is settled, keep the result in the lines file so it survives after the week's live data is gone
            if r.get('res') is not None and pr.get('res') is None and w == po_week:
                pr['res'] = r['res']
                for k in ('pts', 'ptsA', 'ptsB', 'leader', 'leaderFin', 'closest', 'biggest'):
                    if k in r:
                        pr[k] = r[k]
                settled_now.append(pr)
            pl.append(r)
        out['props'] = pl
        graded[wk_s] = out
    if settled_now:
        json.dump(posted, open(lines_path, 'w'), indent=1, ensure_ascii=False)

    # ---------- the model's own lines for this week (what post_lines.py freezes) ----------
    model = None
    if po_week:
        mg = []
        for g in games:
            if 'hFin' not in g:
                continue
            fav_h = g['hFin'] >= g['aFin']
            fav, dog = (g['h'], g['a']) if fav_h else (g['a'], g['h'])
            pf = g['pH'] if fav_h else 1 - g['pH']
            ff, df = (g['hFin'], g['aFin']) if fav_h else (g['aFin'], g['hFin'])
            mlf, mld = book(pf)
            mg.append({'fav': fav, 'dog': dog, 'tier': g['tier'], 'spread': half(ff - df), 'mlFav': mlf, 'mlDog': mld,
                       'total': half(ff + df), 'pFav': round(pf, 4)})
        mg.sort(key=lambda b: (b['tier'] != 'W', min(seed[b['fav']], seed[b['dog']])))
        model = {'games': mg,
                 'title': [[tm, american(odds[tm]['champ']), odds[tm]['champ']] for tm in sorted(odds, key=lambda t: -odds[t]['champ'])],
                 'mud': [[r['tm'], american(r['pLose']), r['pLose']] for r in (mud['rows'] if mud else [])],
                 'high': [[tm, american(hi_cnt[tm] / n), round(hi_cnt[tm] / n, 4)] for tm in sorted(hi_cnt, key=lambda t: -hi_cnt[t]) if hi_cnt[tm]],
                 'low': [[tm, american(lo_cnt[tm] / n), round(lo_cnt[tm] / n, 4)] for tm in sorted(lo_cnt, key=lambda t: -lo_cnt[t]) if lo_cnt[tm]],
                 'clench': prop_sim['clench'], 'blowMedian': round(blow_med, 1) if blow_med else None,
                 'players': {str(tm): [[p['name'], p['proj'], p['state']] for p in live[tm][4]] for tm in live}}

    when = []
    for st, d, s, det in sorted({v for v in state.values()}, key=lambda v: v[1]):
        if st != 'post':
            when.append({'game': s, 'when': det, 'state': st})

    teams = {}
    for tm in T:
        o = next((r for r in owners_out if r['name'] == owner(tm)), None)
        teams[tm] = {'seed': seed[tm], 'strength': round(strength[tm], 1),
                     'titles': o['titles'] if o else 0, 'poW': o['po_w'] if o else 0, 'poL': o['po_l'] if o else 0,
                     'poApps': o['po_apps'] if o else 0}

    return {'weeks': all_weeks, 'roundOf': {str(k): v for k, v in round_of.items()}, 'week': po_week, 'done': po_done,
            'games': games, 'odds': {str(k): v for k, v in odds.items()}, 'nRounds': n_rounds,
            'slots': [[g[1], g[3]] for g in slots], 'mud': mud, 'lore': lore, 'lines': graded, 'model': model,
            'next': when, 'asOf': nfl.get('asOf') if nfl.get('wk') == po_week else None, 'teams': {str(k): v for k, v in teams.items()},
            'weekSd': round(WEEK_SD, 1), 'lineupN': lineup_n,
            'h2h': {f"{g['h']}-{g['a']}": h2h[(T[g['h']][2], T[g['a']][2])][:2] for g in games}}


def ordinal(n):
    return f"{n}{'th' if 11 <= n % 100 <= 13 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"
