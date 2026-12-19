"""Freeze this playoff week's model lines into data/playoff-lines.json, so the site shows them as the posted board.

Usage: python3 scripts/post_lines.py build/results.json [--force]

Run it once lineups are mostly set (Thursday or Friday night). It writes the spreads, moneylines and totals for
every game this week, title and Mud futures, top and bottom score of the week, the ass-clencher and blowout props
and a star duel for each bracket game. It won't overwrite a week that's already posted unless you pass --force;
edit the JSON by hand to move a single line.
"""
import json
import math
import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from playoffs import american, book, phi  # noqa: E402

src = next((a for a in sys.argv[1:] if not a.startswith('--')), 'build/results.json')
force = '--force' in sys.argv
dst = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'data', 'playoff-lines.json')

R = json.load(open(src))
P = R['cur'].get('playoffs')
if not P or not P.get('week') or not P.get('model'):
    sys.exit('No playoff week in progress, nothing to post.')
wk = str(P['week'])
M = P['model']
lines = json.load(open(dst)) if os.path.exists(dst) else {}
if wk in lines and not force:
    sys.exit(f'Week {wk} lines are already posted. Pass --force to replace them.')


def field(rows, top=5):
    """the favorites by name, everyone else as 'the field'"""
    head = rows[:top]
    rest = sum(r[2] for r in rows[top:])
    out = [[r[0], american(r[2])] for r in head]
    if rest > 0:
        out.append(['field', american(rest)])
    return out


def duel(a, b):
    """two players head to head on their projections"""
    sd = math.sqrt((0.53 * max(a[1], 3)) ** 2 + (0.53 * max(b[1], 3)) ** 2)
    pa = phi((a[1] - b[1]) / sd)
    ma, mb = book(pa)
    return {'kind': 'player_h2h', 'a': a[0], 'b': b[0], 'mlA': ma, 'mlB': mb}


props = []
props.append({'kind': 'week_high', 'label': f'Top score of Week {wk}', 'odds': field(M['high'])})
props.append({'kind': 'week_low', 'label': f'Bottom score of Week {wk}', 'odds': field(M['low'])})
if M.get('clench') is not None:
    y, n = book(M['clench'])
    props.append({'kind': 'any_close', 'label': 'Any bracket game decided by under 5 points', 'under': 5, 'yes': y, 'no': n})
if M.get('blowMedian'):
    props.append({'kind': 'max_margin', 'label': 'Biggest bracket-game margin', 'line': math.floor(M['blowMedian']) + 0.5, 'over': '-110', 'under': '-110'})
skill = lambda rows: [r for r in rows if not r[0].endswith('D/ST') and r[2] == 'pre']
for g in M['games']:
    if g['tier'] != 'W':
        continue
    a = max(skill(M['players'].get(str(g['fav']), [])), key=lambda r: r[1], default=None)
    b = max(skill(M['players'].get(str(g['dog']), [])), key=lambda r: r[1], default=None)
    if a and b:
        props.append({**duel(a, b), 'label': 'Star duel'})

entry = {
    'posted': datetime.now(ZoneInfo('America/New_York')).strftime('%a %b %-d, %-I:%M %p ET'),
    'games': [{k: g[k] for k in ('fav', 'dog', 'tier', 'spread', 'mlFav', 'mlDog', 'total')} for g in M['games']],
    'title': [[r[0], r[1]] for r in M['title']],
    'mud': [[r[0], r[1]] for r in M['mud']] if M.get('mud') else [],
    'props': props,
}
lines[wk] = entry
json.dump(lines, open(dst, 'w'), indent=1, ensure_ascii=False)
print(f'Posted Week {wk}: {len(entry["games"])} games, {len(props)} props -> {os.path.relpath(dst)}')
