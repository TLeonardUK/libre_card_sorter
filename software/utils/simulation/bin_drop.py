"""Cards released by the servo at the foot of card_mover_slide, sliding off its lip and falling into a card_bin below.

    python bin_drop.py cards=3 stack=0 trace=1

World x and z as in card_sorter_swing_arm.scad (mm), y across the slide and bin from their shared centre line; the
scene itself is in metres. Geometry is taken from x-z sections of the model at the bin's and slide's centres; bin_dx
moves the bin along x from where card_bin_offset puts it, and lean and floor_deg reshape it as card_bin_skew_offset and
card_bin_floor_angle do.

A card that lands lying on the back wall's ribs comes to rest on the corner of the card below, which stands proud of the
ribs, and stays there leaning on the wall: the "leaning_back" result. Cards that land clear of the back wall settle flat.
Cards are chains of segments along their length, hinged with a card's bending stiffness; air uses MuJoCo's ellipsoid
fluid model, so a card falling at an angle glides as a real one does.
"""
import json
import math
import sys
import numpy as np
import mujoco

MM = 0.001
CARD = [88.0, 63.0]
# card_thickness, which the bin is built for.
BIN_CARD_T = 0.31

# Slide: the bed's top surface is z = SLIDE_C - x, ending in a lip round (SLIDE_END, SLIDE_END_Z).
SLIDE_C = 201.24
SLIDE_END = -80.0
SLIDE_END_Z = 277.0
SLIDE_R = 3.0
SLIDE_TOP = -190.9
SLIDE_INNER = 66.0

# Bin: walls lean back (lean, 30.0686 in the model); the floor runs from its back corner down to its front corner.
FLOOR_FRONT = (101.85, 11.75)
BACK_TOP_Z = 228.39
FRONT_TOP_Z = 239.06
# The back wall's flare, from the wall's top.
FLARE = (-15.73, 11.18)
BIN_INNER_Y = 65.0
RIB_COUNT = 5
RIB_R = 0.8
# Where the flare cut meets the side walls' inner faces, and where it leaves their outer faces.
SIDE_FLARE = ((32.5, 241.5), (40.5, 250.0))


def rot_y(deg):
    return f'euler="0 {deg} 0"'


def slab(name, a, b, half_y, normal_side, attrs, t=4.0):
    # A wall whose face runs along segment a-b in x-z; it sits on the side of that segment opposite normal_side.
    ax, az = a
    bx, bz = b
    length = math.hypot(bx - ax, bz - az)
    ux = (bx - ax) / length
    uz = (bz - az) / length
    nx = -uz
    nz = ux
    if nx * normal_side[0] + nz * normal_side[1] < 0:
        nx = -nx
        nz = -nz
    cx = (ax + bx) * 0.5 - nx * t * 0.5
    cz = (az + bz) * 0.5 - nz * t * 0.5
    ang = -math.degrees(math.atan2(uz, ux))
    return f'<geom name="{name}" type="box" pos="{cx * MM} 0 {cz * MM}" size="{length * 0.5 * MM} {half_y * MM} {t * 0.5 * MM}" {rot_y(ang)} {attrs}/>'


def box(name, x, y, z, attrs):
    return f'<geom name="{name}" type="box" pos="{(x[0] + x[1]) * 0.5 * MM} {(y[0] + y[1]) * 0.5 * MM} {(z[0] + z[1]) * 0.5 * MM}" size="{(x[1] - x[0]) * 0.5 * MM} {(y[1] - y[0]) * 0.5 * MM} {(z[1] - z[0]) * 0.5 * MM}" {attrs}/>'


def wall_x(p0, z, lean):
    # x of a wall leaning back by lean degrees through p0, at height z.
    return p0[0] - (z - p0[1]) * math.tan(math.radians(lean))


def floor_back(p):
    # As card_bin_floor_length: the card, its thickness where it meets the front wall, clearance and the ribs.
    # The front corner stays put, so the back corner moves with the lean and floor angle.
    wall_angle = math.radians(90 - p['lean'] - p['floor_deg'])
    length = CARD[0] + BIN_CARD_T / math.tan(wall_angle) + 0.05 + RIB_R / math.sin(wall_angle)
    fa = math.radians(p['floor_deg'])
    return (FLOOR_FRONT[0] - length * math.cos(fa), FLOOR_FRONT[1] + length * math.sin(fa))


def card_body(name, p):
    n = p['segments']
    seg = CARD[0] / n
    t = p['card_t']
    dens = p['card_mass'] / (CARD[0] * CARD[1] * t * 1e-9)
    ei = p['card_E'] * 1e9 * CARD[1] * MM * (t * MM) ** 3 / 12
    k = ei / (seg * MM)
    inertia = (p['card_mass'] / n) * (seg * MM) ** 2 / 3
    damping = 2 * p['card_zeta'] * math.sqrt(k * inertia)
    attrs = f'friction="{p["mu_cc"]} 0.005 0.0001" density="{dens}" contype="3" conaffinity="3" solref="{p["solref"]} 1" fluidshape="ellipsoid"'
    h = seg * 0.5
    xml = ''
    for i in reversed(range(n)):
        g = f'<geom name="{name}g{i}" type="box" size="{h * MM} {CARD[1] * 0.5 * MM} {t * 0.5 * MM}" {attrs}/>'
        if i == 0:
            xml = f'<body name="{name}"><freejoint/>{g}{xml}</body>'
        else:
            j = f'<joint name="{name}j{i}" type="hinge" axis="0 1 0" pos="{h * MM} 0 0" stiffness="{k}" damping="{damping}"/>'
            xml = f'<body name="{name}s{i}" pos="{-seg * MM} 0 0">{j}{g}{xml}</body>'
    return xml


def slide_geoms(p, pla):
    g = []
    # The slide's bed and its sides; its lip is a capsule.
    bed_a = (SLIDE_TOP, SLIDE_C - SLIDE_TOP)
    lip_x = SLIDE_END - SLIDE_R / math.sqrt(2)
    bed_b = (lip_x, SLIDE_C - lip_x)
    g.append(slab('bed', bed_a, bed_b, SLIDE_INNER * 0.5, (1, 1), pla, t=SLIDE_R))
    g.append(f'<geom name="lip" type="capsule" pos="{SLIDE_END * MM} 0 {SLIDE_END_Z * MM}" size="{SLIDE_R * MM} {(SLIDE_INNER * 0.5 - SLIDE_R) * MM}" euler="90 0 0" {pla}/>')
    if p['curve_deg'] < 45:
        # The bed carried on past the lip, curving up by radius curve_r until it heads down at curve_deg.
        def normal(deg):
            return (math.sin(math.radians(deg)), math.cos(math.radians(deg)))
        n45 = normal(45)
        tangent = (SLIDE_END + SLIDE_R * n45[0], SLIDE_END_Z + SLIDE_R * n45[1])
        centre = (tangent[0] + p['curve_r'] * n45[0], tangent[1] + p['curve_r'] * n45[1])
        steps = 12
        last = tangent
        for k in range(1, steps + 1):
            deg = 45 + (p['curve_deg'] - 45) * k / steps
            nk = normal(deg)
            pt = (centre[0] - p['curve_r'] * nk[0], centre[1] - p['curve_r'] * nk[1])
            g.append(slab(f'curve{k}', last, pt, SLIDE_INNER * 0.5, nk, pla, t=SLIDE_R))
            last = pt
        nk = normal(p['curve_deg'])
        g.append(f'<geom name="curvelip" type="capsule" pos="{(last[0] - SLIDE_R * nk[0]) * MM} 0 {(last[1] - SLIDE_R * nk[1]) * MM}" size="{SLIDE_R * MM} {(SLIDE_INNER * 0.5 - SLIDE_R) * MM}" euler="90 0 0" {pla}/>')
    for s in (-1, 1):
        y = sorted([s * SLIDE_INNER * 0.5, s * (SLIDE_INNER * 0.5 + 3)])
        g.append(f'<geom name="sslide{s}" type="box" pos="{(bed_a[0] + bed_b[0]) * 0.5 * MM} {(y[0] + y[1]) * 0.5 * MM} {((bed_a[1] + bed_b[1]) * 0.5 + 15) * MM}" size="{math.hypot(bed_b[0] - bed_a[0], bed_b[1] - bed_a[1]) * 0.5 * MM} {1.5 * MM} {20 * MM}" euler="0 45 0" {pla}/>')
    return g


def build(p):
    pla = f'friction="{p["mu_pla"]} 0.005 0.0001" contype="1" conaffinity="1" priority="1"'
    hy = BIN_INNER_Y * 0.5 + 8
    g = []
    stack = p['stack']

    lean = p['lean']
    back_low = floor_back(p)
    front_top = (wall_x(FLOOR_FRONT, FRONT_TOP_Z, lean), FRONT_TOP_Z)
    back_top = (wall_x(back_low, BACK_TOP_Z, lean), BACK_TOP_Z)
    flare_top = (back_top[0] + FLARE[0], back_top[1] + FLARE[1])
    g.append(slab('backwall', back_low, back_top, hy, (1, 0), pla))
    g.append(slab('flare', back_top, flare_top, hy, (1, 1), pla))
    # Ribs down the back wall, centred on its face, from the floor to the flare.
    for k in range(RIB_COUNT):
        y = BIN_INNER_Y * ((k + 0.5) / RIB_COUNT - 0.5)
        g.append(f'<geom name="rib{k}" type="capsule" fromto="{back_low[0] * MM} {y * MM} {back_low[1] * MM} {back_top[0] * MM} {y * MM} {back_top[1] * MM}" size="{RIB_R * MM}" {pla}/>')
    g.append(slab('frontwall', FLOOR_FRONT, front_top, hy, (-1, 0), pla))
    g.append(slab('floor', back_low, FLOOR_FRONT, hy, (0, 1), pla))
    for s in (-1, 1):
        g.append(box(f'side{s}', [-80, 160], sorted([s * BIN_INNER_Y * 0.5, s * (BIN_INNER_Y * 0.5 + 4)]), [0, SIDE_FLARE[0][1]], pla))
        # The flare cut chamfers the side walls' tops outwards.
        (y0, z0), (y1, z1) = SIDE_FLARE
        ln = math.hypot(y1 - y0, z1 - z0)
        ang = math.degrees(math.atan2(z1 - z0, y1 - y0))
        ny = -(z1 - z0) / ln
        nz = (y1 - y0) / ln
        cy = s * ((y0 + y1) * 0.5 - ny * 2)
        cz = (z0 + z1) * 0.5 - nz * 2
        g.append(f'<geom name="sflare{s}" type="box" pos="{40 * MM} {cy * MM} {cz * MM}" size="{120 * MM} {ln * 0.5 * MM} {2 * MM}" euler="{s * ang} 0 0" {pla}/>')

    # Cards already in the bin, as a block whose top lies `stack` mm above the floor.
    if stack > 0:
        fa = math.atan2(back_low[1] - FLOOR_FRONT[1], FLOOR_FRONT[0] - back_low[0])
        nx = math.sin(fa)
        nz = math.cos(fa)
        top_b = (back_low[0] + nx * stack, back_low[1] + nz * stack)
        top_f = (FLOOR_FRONT[0] + nx * stack, FLOOR_FRONT[1] + nz * stack)
        # Clip the top line to the walls.
        def on_wall(pt, wall_p0):
            # Slide pt along the floor direction until it meets the wall through wall_p0.
            ux = math.cos(fa)
            uz = -math.sin(fa)
            tl = math.tan(math.radians(lean))
            # wall: x = wall_p0.x - (z - wall_p0.z) * tl
            s_ = ((wall_p0[0] - (pt[1] - wall_p0[1]) * tl) - pt[0]) / (ux + uz * tl)
            return (pt[0] + ux * s_, pt[1] + uz * s_)
        tb = on_wall(top_b, back_low)
        tf = on_wall(top_f, FLOOR_FRONT)
        verts = []
        for (x, z) in (back_low, FLOOR_FRONT, tf, tb):
            for y in (-BIN_INNER_Y * 0.5, BIN_INNER_Y * 0.5):
                verts.append(f'{x * MM} {y * MM} {z * MM}')
        mesh = f'<mesh name="stack" vertex="{" ".join(verts)}"/>'
        g.append(f'<geom name="stack" type="mesh" mesh="stack" {pla.replace(str(p["mu_pla"]), str(p["mu_cc"]))}/>')
    else:
        mesh = ''

    bin_geoms = g
    g = slide_geoms(p, pla)

    cards = []
    for i in range(p['cards']):
        cards.append(card_body(f'card{i}', p))

    return f'''<mujoco>
  <option timestep="{p['dt']}" cone="elliptic" impratio="10" integrator="implicitfast" density="{1.2 * p['air']}" viscosity="{1.8e-5 * p['air']}"/>
  <asset>{mesh}</asset>
  <default><geom solref="{p['solref']} 1" solimp="0.99 0.999 0.0001" condim="3" margin="0"/></default>
  <worldbody>
    <body name="bin" pos="{p['bin_dx'] * MM} 0 0">{"".join(bin_geoms)}</body>
    {"".join(g)}
    <body name="stop" mocap="true" pos="0 0 0"><geom name="stop" type="box" size="{2 * MM} {3 * MM} {6 * MM}" euler="0 45 0" {pla}/></body>
    {"".join(cards)}
  </worldbody>
</mujoco>'''


def segment_ids(m, i):
    ids = [mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_BODY, f'card{i}')]
    k = 1
    while True:
        b = mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_BODY, f'card{i}s{k}')
        if b < 0:
            return ids
        ids.append(b)
        k += 1


def stop_pose(x_edge, open_frac):
    # The servo's arm stands across the slot just past the card's lower edge; opening drops it straight down under the bed.
    n = (1 / math.sqrt(2), 1 / math.sqrt(2))
    u = (1 / math.sqrt(2), -1 / math.sqrt(2))
    along = 2.3
    out = 6 - open_frac * 14
    return [(x_edge + u[0] * along + n[0] * out) * MM, 0, (SLIDE_C - x_edge + u[1] * along + n[1] * out) * MM]


def place_card(m, d, i, x_edge, y, yaw_deg, p):
    # Lying on the bed, its lower (leading) edge at x_edge.
    ids = segment_ids(m, i)
    seg = CARD[0] / p['segments']
    n = (1 / math.sqrt(2), 1 / math.sqrt(2))
    off = p['card_t'] * 0.5 + 0.02
    u = (1 / math.sqrt(2), -1 / math.sqrt(2))
    centre = np.array([x_edge - u[0] * CARD[0] * 0.5 + n[0] * off, y, SLIDE_C - x_edge - u[1] * CARD[0] * 0.5 + n[1] * off])
    qy = [math.cos(math.radians(22.5)), 0, math.sin(math.radians(22.5)), 0]
    qz = [math.cos(math.radians(yaw_deg) * 0.5), 0, 0, math.sin(math.radians(yaw_deg) * 0.5)]
    q = np.zeros(4)
    # Yawed in the bed's plane, about the card's centre.
    mujoco.mju_mulQuat(q, np.array(qy), np.array(qz))
    lead = np.zeros(3)
    mujoco.mju_rotVecQuat(lead, np.array([CARD[0] * 0.5 - seg * 0.5, 0, 0]), q)
    root = centre + lead
    j = m.body_jntadr[ids[0]]
    a = m.jnt_qposadr[j]
    d.qpos[a:a + 7] = [root[0] * MM, root[1] * MM, root[2] * MM, q[0], q[1], q[2], q[3]]
    d.qvel[m.jnt_dofadr[j]:m.jnt_dofadr[j] + 6] = 0
    for b in ids[1:]:
        jj = m.body_jntadr[b]
        d.qpos[m.jnt_qposadr[jj]] = 0
        d.qvel[m.jnt_dofadr[jj]] = 0


def park_card(m, d, i):
    ids = segment_ids(m, i)
    j = m.body_jntadr[ids[0]]
    a = m.jnt_qposadr[j]
    d.qpos[a:a + 7] = [1.0 + i * 0.2, 0, 0.1, 1, 0, 0, 0]
    d.qvel[m.jnt_dofadr[j]:m.jnt_dofadr[j] + 6] = 0


def card_points(m, d, i):
    out = []
    for b in segment_ids(m, i):
        out.append(d.xpos[b] / MM)
    return np.array(out)


def card_speed(m, d, i):
    v = 0.0
    vel = np.zeros(6)
    for b in segment_ids(m, i):
        mujoco.mj_objectVelocity(m, d, mujoco.mjtObj.mjOBJ_BODY, b, vel, 0)
        v = max(v, float(np.linalg.norm(vel[3:])))
    return v


def run(p, log=False):
    m = mujoco.MjModel.from_xml_string(build(p))
    d = mujoco.MjData(m)
    dt = m.opt.timestep
    rng = np.random.default_rng(p['seed'])
    for i in range(p['cards']):
        park_card(m, d, i)
    stop_mocap = m.body_mocapid[mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_BODY, 'stop')]
    results = []
    for i in range(p['cards']):
        x_edge = p['stop_x']
        place_card(m, d, i, x_edge, rng.uniform(-p['y_spread'], p['y_spread']), rng.uniform(-p['yaw_spread'], p['yaw_spread']), p)
        d.mocap_pos[stop_mocap] = stop_pose(x_edge, 0)
        mujoco.mj_forward(m, d)
        for k in range(int(0.05 / dt)):
            mujoco.mj_step(m, d)
        n_open = int(p['open_time'] / dt)
        trace_every = int(p['trace_every'] / dt) if p['trace'] else 0
        t = 0
        min_angle = 999.0
        max_angle = -999.0
        touched = set()
        settled_for = 0
        total = int(p['max_time'] / dt)
        while t < total:
            if t <= n_open:
                d.mocap_pos[stop_mocap] = stop_pose(x_edge, min(1.0, t / max(1, n_open)))
            mujoco.mj_step(m, d)
            t += 1
            if t % 200 == 0:
                pts = card_points(m, d, i)
                ang = math.degrees(math.atan2(pts[-1][2] - pts[0][2], pts[0][0] - pts[-1][0]))
                if pts[:, 2].max() < BACK_TOP_Z:
                    min_angle = min(min_angle, ang)
                    max_angle = max(max_angle, ang)
                for k in range(d.ncon):
                    c = d.contact[k]
                    for a, o in ((c.geom1, c.geom2), (c.geom2, c.geom1)):
                        if m.geom_bodyid[a] in segment_ids(m, i):
                            touched.add((mujoco.mj_id2name(m, mujoco.mjtObj.mjOBJ_GEOM, o) or '').rstrip('0123456789g').rstrip('s'))
                if trace_every and t % trace_every == 0:
                    print(f'{t * dt:6.3f}s lead x {pts[0][0]:7.1f} z {pts[0][2]:6.1f} tail x {pts[-1][0]:7.1f} z {pts[-1][2]:6.1f} angle {ang:6.1f} v {card_speed(m, d, i):5.2f}')
                if t * dt > 0.4 and card_speed(m, d, i) < 0.005:
                    settled_for += 200
                    if settled_for * dt > 0.15:
                        break
                else:
                    settled_for = 0
        pts = card_points(m, d, i)
        # Angle of the card's chord below horizontal, positive descending towards the front (+x) wall like the floor.
        lead = pts[0]
        tail = pts[-1]
        if lead[0] < tail[0]:
            lead, tail = tail, lead
        ang = math.degrees(math.atan2(tail[2] - lead[2], lead[0] - tail[0]))
        if abs(ang - p['floor_deg']) < 8:
            state = 'flat'
        elif ang > 45:
            state = 'leaning_back'
        elif ang < -45:
            state = 'standing_forward'
        else:
            state = 'other'
        r = {'card': i, 'state': state, 'angle': round(ang, 1), 'time': round(t * dt, 2), 'settled': settled_for > 0,
             'z_low': round(float(pts[:, 2].min()), 1), 'z_high': round(float(pts[:, 2].max()), 1),
             'min_angle_in_bin': round(min_angle, 1), 'max_angle_in_bin': round(max_angle, 1), 'touched': sorted(touched)}
        results.append(r)
        if log:
            print(json.dumps(r))
    return results


DEFAULT = {
    'cards': 3, 'stack': 0.0, 'seed': 0, 'dt': 2.5e-5, 'solref': 1e-4, 'air': 1.0,
    'mu_pla': 0.35, 'mu_cc': 0.4, 'card_t': 0.31, 'card_mass': 0.00175, 'card_E': 4.0, 'card_zeta': 0.1, 'segments': 8,
    'stop_x': -95.0, 'open_time': 0.08, 'y_spread': 0.5, 'yaw_spread': 1.0,
    'lean': 30.0686, 'floor_deg': 28.0, 'bin_dx': 0.0, 'curve_deg': 45.0, 'curve_r': 30.0, 'max_time': 3.0, 'trace': 0, 'trace_every': 0.01,
}

if __name__ == '__main__':
    p = dict(DEFAULT)
    for arg in sys.argv[1:]:
        k, v = arg.split('=')
        p[k] = type(DEFAULT[k])(v)
    run(p, log=True)
