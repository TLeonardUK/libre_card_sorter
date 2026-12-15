"""Cards released by the servo at the foot of card_mover_slide, sliding off its lip and falling into a card_drawer below,
one after another, so a pile builds up.

    python drawer_drop.py cards=20 floor=-196.4:29,26.4:29

Every card in the scene costs time each step even at rest, so only the newest keep_dynamic cards move; older ones are
frozen where they settled, as fixed geoms, and the scene is rebuilt for each drop. A new card can still push the cards
just before it, but not the pile below them.

World x and z as in card_sorter_swing_arm.scad (mm), y across the slide and drawer from their shared centre line. The
slide, cards and release are bin_drop.py's. floor is the inner floor's x-z profile, from the back wall to the front wall,
by default the model's (card_drawer_floor_z, card_drawer_floor_angle).
"""
import json
import math
import sys
import numpy as np
import mujoco
from bin_drop import MM, CARD, DEFAULT as BIN_DEFAULT, slab, box, slide_geoms, card_body, place_card, stop_pose, segment_ids, card_points, card_speed

# Inner faces, from card_drawer_inner_x, card_drawer_y and card_drawer_wall.
BACK_X = -196.4
FRONT_X = 26.4
INNER_Y = 76.8
BOTTOM_Z = 20.0
TOP_Z = 258.0
BACK_TOP_Z = 190.0


def parse_floor(text):
    out = []
    for pair in text.split(','):
        x, z = pair.split(':')
        out.append((float(x), float(z)))
    return out


def build(p, dynamic, frozen):
    pla = f'friction="{p["mu_pla"]} 0.005 0.0001" contype="1" conaffinity="1" priority="1"'
    hy = INNER_Y * 0.5 + 3
    g = []
    floor = parse_floor(p['floor'])
    for k in range(len(floor) - 1):
        g.append(slab(f'floor{k}', floor[k], floor[k + 1], hy, (0, 1), pla))
    g.append(box('backwall', [BACK_X - 3, BACK_X], [-hy, hy], [BOTTOM_Z, BACK_TOP_Z], pla))
    g.append(box('frontwall', [FRONT_X, FRONT_X + 3], [-hy, hy], [BOTTOM_Z, TOP_Z], pla))
    for s in (-1, 1):
        g.append(box(f'side{s}', [BACK_X - 3, FRONT_X + 3], sorted([s * INNER_Y * 0.5, s * (INNER_Y * 0.5 + 3)]), [BOTTOM_Z, TOP_Z], pla))
    g += slide_geoms(p, pla)
    # Frozen cards, as world geoms, which MuJoCo doesn't collide with each other or the walls.
    for k, (pos, quat, length) in enumerate(frozen):
        g.append(f'<geom name="frozen{k}" type="box" size="{length * 0.5 * MM} {CARD[1] * 0.5 * MM} {p["card_t"] * 0.5 * MM}" pos="{pos[0]} {pos[1]} {pos[2]}" quat="{quat[0]} {quat[1]} {quat[2]} {quat[3]}" friction="{p["mu_cc"]} 0.005 0.0001"/>')
    cards = []
    for i in dynamic:
        cards.append(card_body(f'card{i}', p))
    return f'''<mujoco>
  <option timestep="{p['dt']}" cone="elliptic" impratio="10" integrator="{p['integrator']}" density="{1.2 * p['air']}" viscosity="{1.8e-5 * p['air']}"/>
  <size memory="{p['memory']}"/>
  <default><geom solref="{p['solref']} 1" solimp="0.99 0.999 0.0001" condim="3" margin="0"/></default>
  <worldbody>
    {"".join(g)}
    <body name="stop" mocap="true" pos="0 0 0"><geom name="stop" type="box" size="{2 * MM} {3 * MM} {6 * MM}" euler="0 45 0" {pla}/></body>
    {"".join(cards)}
  </worldbody>
</mujoco>'''


def save_state(m, d, i):
    out = []
    for b in segment_ids(m, i):
        j = m.body_jntadr[b]
        n = 7 if m.jnt_type[j] == mujoco.mjtJoint.mjJNT_FREE else 1
        nv = 6 if n == 7 else 1
        out.append((d.qpos[m.jnt_qposadr[j]:m.jnt_qposadr[j] + n].copy(), d.qvel[m.jnt_dofadr[j]:m.jnt_dofadr[j] + nv].copy()))
    return out


def load_state(m, d, i, state):
    for b, (qpos, qvel) in zip(segment_ids(m, i), state):
        j = m.body_jntadr[b]
        d.qpos[m.jnt_qposadr[j]:m.jnt_qposadr[j] + len(qpos)] = qpos
        d.qvel[m.jnt_dofadr[j]:m.jnt_dofadr[j] + len(qvel)] = qvel


def frozen_geoms(m, d, i, p):
    # A card at rest as boxes: one if it lies straight, as most do, else one per segment. Fewer geoms keep collision
    # checks against a big pile cheap.
    ids = segment_ids(m, i)
    seg = CARD[0] / p['segments']
    straight = True
    for b in ids[1:]:
        dot = abs(float(np.dot(d.xquat[b], d.xquat[ids[0]])))
        if dot < math.cos(math.radians(p['merge_deg']) * 0.5):
            straight = False
    if straight:
        centre = np.zeros(3)
        for b in ids:
            centre += d.xpos[b] / len(ids)
        return [(centre, d.xquat[ids[0]].copy(), CARD[0])]
    out = []
    for b in ids:
        out.append((d.xpos[b].copy(), d.xquat[b].copy(), seg))
    return out


def run(p, log=False):
    rng = np.random.default_rng(p['seed'])
    dynamic = []
    frozen = []
    states = {}
    poses = {}
    points = {}
    results = []
    for i in range(p['cards']):
        if len(dynamic) >= p['keep_dynamic']:
            oldest = dynamic.pop(0)
            frozen += poses.pop(oldest)
            states.pop(oldest)
        dynamic.append(i)
        m = mujoco.MjModel.from_xml_string(build(p, dynamic, frozen))
        d = mujoco.MjData(m)
        dt = m.opt.timestep
        for j in dynamic[:-1]:
            load_state(m, d, j, states[j])
        stop_mocap = m.body_mocapid[mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_BODY, 'stop')]
        x_edge = p['stop_x']
        place_card(m, d, i, x_edge, rng.uniform(-p['y_spread'], p['y_spread']), rng.uniform(-p['yaw_spread'], p['yaw_spread']), p)
        d.mocap_pos[stop_mocap] = stop_pose(x_edge, 0)
        mujoco.mj_forward(m, d)
        for k in range(int(0.05 / dt)):
            mujoco.mj_step(m, d)
        n_open = int(p['open_time'] / dt)
        t = 0
        first_z = None
        settled_for = 0
        total = int(p['max_time'] / dt)
        while t < total:
            if t <= n_open:
                d.mocap_pos[stop_mocap] = stop_pose(x_edge, min(1.0, t / max(1, n_open)))
            mujoco.mj_step(m, d)
            t += 1
            if t % 200 == 0:
                pts = card_points(m, d, i)
                # Where the card first comes down below the slide's lip, to see where it lands rather than where it ends up.
                if first_z is None and pts[:, 2].min() < p['first_contact_z']:
                    first_z = [round(float(pts[:, 0].mean()), 1), round(t * dt, 3)]
                if t * dt > 0.4 and card_speed(m, d, i) < 0.005:
                    settled_for += 200
                    if settled_for * dt > 0.15:
                        break
                else:
                    settled_for = 0
        for j in dynamic:
            states[j] = save_state(m, d, j)
            poses[j] = frozen_geoms(m, d, j, p)
            points[j] = card_points(m, d, j)
        pts = points[i]
        lead = pts[0]
        tail = pts[-1]
        if lead[0] < tail[0]:
            lead, tail = tail, lead
        r = {'card': i, 'x': round(float(pts[:, 0].mean()), 1), 'x_range': [round(float(pts[:, 0].min()), 1), round(float(pts[:, 0].max()), 1)],
             'z_range': [round(float(pts[:, 2].min()), 1), round(float(pts[:, 2].max()), 1)], 'y': round(float(pts[:, 1].mean()), 1),
             'angle': round(math.degrees(math.atan2(tail[2] - lead[2], lead[0] - tail[0])), 1), 'first_low': first_z,
             'time': round(t * dt, 2), 'settled': settled_for > 0}
        results.append(r)
        if log:
            print(json.dumps(r), flush=True)
    # Every card's segment centres where it came to rest, as the last few can still have been pushed about.
    final = []
    for i in range(p['cards']):
        final.append(np.round(points[i], 1).tolist())
    return {'drops': results, 'final': final}


DEFAULT = dict(BIN_DEFAULT)
DEFAULT.update({'cards': 10, 'floor': f'{BACK_X}:27.5,{FRONT_X}:131.4', 'first_contact_z': 150.0, 'max_time': 4.0, 'keep_dynamic': 4, 'integrator': 'Euler', 'merge_deg': 2.0, 'memory': '1G'})

if __name__ == '__main__':
    p = dict(DEFAULT)
    for arg in sys.argv[1:]:
        k, v = arg.split('=')
        p[k] = type(DEFAULT[k])(v)
    out = run(p, log=True)
    print(json.dumps({'final': out['final']}))
